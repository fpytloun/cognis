"""Route contract tests for Chat v2."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from pydantic import ValidationError

from cognis.api.app import create_app
from cognis.api.chat_v2 import routes as chat_v2_routes
from cognis.api.chat_v2 import shared_snapshot_cache as snapshot_cache_module
from cognis.api.chat_v2.cursors import (
    CursorLineageEntry,
    CursorSessionWatermark,
    InternalChatCursorPayload,
    encode_cursor,
)
from cognis.api.chat_v2.routes import (
    _cursor_secret,
    _load_session_context,
    _load_task_step_context,
    _scoped_tool_output_page,
    _session_read_ref,
    chat_v2_cancel_turn,
    chat_v2_client_performance,
    chat_v2_conversation_work,
    chat_v2_delete_queued_message,
    chat_v2_send_message,
    chat_v2_session_snapshot,
    chat_v2_session_sync,
    chat_v2_session_timeline,
    chat_v2_session_work,
    chat_v2_snapshot,
    chat_v2_snapshot_cache_only,
    chat_v2_task_step_snapshot,
    chat_v2_task_step_sync,
    chat_v2_task_step_timeline,
    chat_v2_task_step_work,
    chat_v2_update_queued_message,
    router,
)
from cognis.api.chat_v2.schemas import (
    ChatSyncResponse,
    ClientPerformanceRequest,
    ControlMutationV2Request,
    QueueUpdateV2Request,
    RuntimeAuthority,
    SendMessageV2Request,
    TimelineBackfillResponse,
    TimelineScope,
)
from cognis.api.chat_v2.shared_snapshot_cache import SnapshotRequestTrace
from cognis.api.chat_v2.snapshot_coordinator import ConversationSnapshotContext
from cognis.api.chat_v2.sync import (
    PROJECTION_VERSION,
    runtime_overlay_from_input,
)
from cognis.api.common import AuthenticatedUser
from cognis.core.turn_scheduler import TurnError
from cognis.providers.guardrails.events import EventStoreAuthority
from tests.unit.api.chat_v2.test_cached_event_store import (
    AUTHORITY,
    Delegate,
    FakeClock,
    FakeRedis,
    build_test_snapshot,
    make_cache,
    make_snapshot_cache,
)


@pytest.mark.asyncio
async def test_provider_options_enforce_author_access_before_catalog(monkeypatch) -> None:
    catalog = AsyncMock()
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(providers=SimpleNamespace(llm=catalog)))
    )
    loader = AsyncMock(side_effect=HTTPException(403, "Not the author"))
    monkeypatch.setattr(chat_v2_routes, "_load_read_context", loader)
    with pytest.raises(HTTPException) as error:
        await chat_v2_routes.get_retry_provider_options(request, "conv-a")
    assert error.value.status_code == 403
    loader.assert_awaited_once_with(request, "conv-a", author_only=True)
    catalog.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_options_route_uses_current_wait_and_excludes_old_failures(
    monkeypatch,
) -> None:
    from cognis.core import retry_provider_options as options_module
    from cognis.store.direct_turns import DirectTurnStore

    turn = {
        "turn_id": "turn-a",
        "status": "waiting",
        "provider_id": "anthropic",
        "model": "claude-sonnet-4",
        "retry_reason": "server_error",
    }
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                turn_scheduler=SimpleNamespace(
                    durable_runtime_context=AsyncMock(return_value={"running": turn})
                ),
                session_factory=None,
                providers=SimpleNamespace(llm=object()),
            )
        )
    )
    monkeypatch.setattr(chat_v2_routes, "_load_read_context", AsyncMock())
    monkeypatch.setattr(
        chat_v2_routes,
        "require_current_user",
        lambda request: SimpleNamespace(email="user@example.com"),
    )
    monkeypatch.setattr(chat_v2_routes, "forbid_mutation_for_viewer", lambda request: None)
    service = AsyncMock(
        return_value=[{"provider_id": "backup", "display_name": "Backup", "model": turn["model"]}]
    )
    monkeypatch.setattr(options_module, "retry_provider_options", service)
    monkeypatch.setattr(
        DirectTurnStore,
        "get_conversation_runtime_authority_row",
        AsyncMock(
            return_value=SimpleNamespace(
                turn_id="turn-a",
                status="recoverable",
                outcome={"retry_target": {"scope": "provider_model", **turn}},
            )
        ),
    )
    result = await chat_v2_routes.get_retry_provider_options(request, "conv-a")
    assert result.turn_id == "turn-a"
    assert result.options[0].provider_id == "backup"
    assert service.call_args.kwargs["active_turn"]["model"] == turn["model"]
    result = await chat_v2_routes.get_retry_provider_options(
        request, "conv-a", turn_id="old-turn", provider_id="anthropic", model=turn["model"]
    )
    assert result.options == []
    assert service.await_count == 1


def test_chat_v2_read_routes_are_registered() -> None:
    routes = {
        (next(iter(route.methods)), route.path)
        for route in router.routes
        if isinstance(route, APIRoute)
    }

    assert ("GET", "/api/v1/chat/v2/conversations/{conversation_id}/snapshot") in routes
    assert (
        "GET",
        "/api/v1/chat/v2/conversations/{conversation_id}/retry-provider-options",
    ) in routes
    assert (
        "GET",
        "/api/v1/chat/v2/conversations/{conversation_id}/snapshot/cache-only",
    ) in routes
    assert ("GET", "/api/v1/chat/v2/conversations/{conversation_id}/sync") in routes
    assert ("GET", "/api/v1/chat/v2/conversations/{conversation_id}/timeline") in routes
    assert ("POST", "/api/v1/chat/v2/client-performance") in routes
    assert ("GET", "/api/v1/chat/v2/conversations/{conversation_id}/work") in routes
    assert ("GET", "/api/v1/chat/v2/sessions/{session_id}/work") in routes
    assert ("GET", "/api/v1/chat/v2/task-steps/{step_run_id}/work") in routes
    assert (
        "GET",
        "/api/v1/chat/v2/conversations/{conversation_id}/tool-outputs/{call_id}",
    ) in routes
    assert ("GET", "/api/v1/chat/v2/sessions/{session_id}/tool-outputs/{call_id}") in routes
    assert ("GET", "/api/v1/chat/v2/task-steps/{step_run_id}/tool-outputs/{call_id}") in routes
    assert (
        "PUT",
        "/api/v1/chat/v2/conversations/{conversation_id}/messages/{client_txn_id}",
    ) in routes
    assert (
        "PUT",
        "/api/v1/chat/v2/conversations/{conversation_id}/commands/{client_txn_id}",
    ) in routes
    assert (
        "POST",
        "/api/v1/chat/v2/conversations/{conversation_id}/assistant-messages/fork",
    ) in routes
    assert ("POST", "/api/v1/chat/v2/conversations/{conversation_id}/cancel") in routes
    assert (
        "DELETE",
        "/api/v1/chat/v2/conversations/{conversation_id}/queue/{queue_id}",
    ) in routes
    assert (
        "PATCH",
        "/api/v1/chat/v2/conversations/{conversation_id}/queue/{queue_id}",
    ) in routes
    assert not any("/e2e/" in route.path for route in router.routes)
    for route in router.routes:
        if isinstance(route, APIRoute) and route.path.endswith("/sync"):
            assert {parameter.name for parameter in route.dependant.query_params} == {
                "cursor",
                "limit",
            }


@pytest.mark.asyncio
async def test_cache_only_route_authorizes_before_cache_read_and_returns_no_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = cast(Any, SimpleNamespace())
    snapshot = cast(Any, SimpleNamespace())
    calls: list[str] = []

    async def load(_request: Any, _conversation_id: str) -> Any:
        calls.append("authorize")
        return context

    async def cached(_app: Any, received: Any) -> tuple[Any, str]:
        calls.append("cache")
        assert received is context
        return snapshot, "hit_l1"

    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load)
    monkeypatch.setattr(chat_v2_routes, "get_cached_chat_snapshot_coordinated", cached)
    response = SimpleNamespace(headers={})
    request = SimpleNamespace(app=SimpleNamespace())

    result = await chat_v2_snapshot_cache_only(cast(Any, request), "conv-1", cast(Any, response))

    assert result is snapshot
    assert calls == ["authorize", "cache"]
    assert response.headers["Cache-Control"] == "private, no-store"


@pytest.mark.asyncio
async def test_cache_only_route_miss_returns_empty_no_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        chat_v2_routes,
        "_load_read_context",
        AsyncMock(return_value=cast(Any, SimpleNamespace())),
    )
    monkeypatch.setattr(
        chat_v2_routes,
        "get_cached_chat_snapshot_coordinated",
        AsyncMock(return_value=(None, "miss")),
    )
    response = SimpleNamespace(headers={})

    result = await chat_v2_snapshot_cache_only(
        cast(Any, SimpleNamespace(app=SimpleNamespace())),
        "conv-1",
        cast(Any, response),
    )

    assert result.status_code == 204
    assert result.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_conversation_work_route_uses_bounded_typed_backfill_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = ConversationSnapshotContext(
        scope=cast(Any, SimpleNamespace(key="conversation:conv-1")),
        conversation=cast(Any, SimpleNamespace()),
        session_refs=[],
        event_store=None,
        cursor_secret="secret",
        queue=cast(Any, SimpleNamespace()),
        state=cast(Any, SimpleNamespace()),
        runtime_input=cast(Any, SimpleNamespace()),
        session_cache=None,
        event_post_processor=cast(Any, AsyncMock()),
        owner_email="owner@example.com",
        conversation_id="conv-1",
    )
    expected = SimpleNamespace()
    load_context = AsyncMock(return_value=context)
    build_graph = AsyncMock(return_value=expected)
    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load_context)
    monkeypatch.setattr(chat_v2_routes, "_build_work_graph_projection", build_graph)

    result = await chat_v2_conversation_work(
        SimpleNamespace(app=SimpleNamespace()),
        "conv-1",
        limit=100,
    )

    assert result is expected
    build_graph.assert_awaited_once()
    assert build_graph.await_args.args[1] is context
    assert build_graph.await_args.kwargs == {
        "before": None,
        "limit": 100,
        "category": None,
        "from_time": None,
        "to_time": None,
        "exact_session_id": None,
        "detail": "full",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "loader_name", "identifier"),
    [
        (chat_v2_conversation_work, "_load_read_context", "conv-1"),
        (chat_v2_session_work, "_load_session_context", "session-1"),
        (chat_v2_task_step_work, "_load_task_step_context", "step-1"),
    ],
)
async def test_work_route_families_forward_exact_session_filter(
    monkeypatch: pytest.MonkeyPatch,
    route: Any,
    loader_name: str,
    identifier: str,
) -> None:
    context = SimpleNamespace()
    monkeypatch.setattr(chat_v2_routes, loader_name, AsyncMock(return_value=context))
    build_graph = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(chat_v2_routes, "_build_work_graph_projection", build_graph)

    await route(
        SimpleNamespace(app=SimpleNamespace()),
        identifier,
        limit=10,
        filter_session_id="session-exact",
    )

    assert build_graph.await_args.kwargs["exact_session_id"] == "session-exact"


def test_activity_overview_route_families_are_in_generated_openapi() -> None:
    document = create_app().openapi()

    for path in (
        "/api/v1/chat/v2/conversations/{conversation_id}/activity-overview",
        "/api/v1/chat/v2/sessions/{session_id}/activity-overview",
        "/api/v1/chat/v2/task-steps/{step_run_id}/activity-overview",
    ):
        operation = document["paths"][path]["get"]
        schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema == {"$ref": "#/components/schemas/ActivityOverviewResponse"}
        detail = next(item for item in operation["parameters"] if item["name"] == "detail")
        assert detail["schema"]["default"] == "lightweight"
        assert detail["schema"]["enum"] == ["lightweight", "full"]
    snapshot_schema = document["components"]["schemas"]["ChatSnapshot"]
    assert snapshot_schema["properties"]["activity_overview"]["anyOf"][0] == {
        "$ref": "#/components/schemas/ActivityOverviewResponse"
    }
    assert snapshot_schema["properties"]["activity_overview"]["anyOf"][1] == {"type": "null"}
    assert "activity_overview" not in snapshot_schema["required"]
    overview_schema = document["components"]["schemas"]["ActivityOverviewResponse"]
    assert "overview_revision" in overview_schema["required"]
    assert overview_schema["properties"]["detail"]["default"] == "lightweight"
    assert overview_schema["properties"]["recent_work"]["$ref"] == (
        "#/components/schemas/ActivityRecentWork"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["session", "task_step"])
@pytest.mark.parametrize("overview_behavior", ["pending", "raising"])
async def test_scoped_snapshots_do_not_build_activity_overview(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    overview_behavior: str,
) -> None:
    async def pending_overview(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.Event().wait()

    async def raising_overview(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("activity overview failed")

    snapshot = SimpleNamespace(activity_overview=None)
    monkeypatch.setattr(chat_v2_routes, "build_chat_snapshot", AsyncMock(return_value=snapshot))
    build_overview = AsyncMock(
        side_effect=pending_overview if overview_behavior == "pending" else raising_overview
    )
    monkeypatch.setattr(chat_v2_routes, "_build_activity_overview", build_overview)
    scope = (
        TimelineScope(key="session:id", kind="session", session_id="id")
        if kind == "session"
        else TimelineScope(
            key="task_step:id",
            kind="task_step",
            task_id="task-id",
            step_run_id="id",
        )
    )
    context = {"scope": scope}
    request = cast(Any, SimpleNamespace())

    result = await chat_v2_routes._build_scoped_snapshot(request, context)

    assert result is snapshot
    build_overview.assert_not_awaited()
    chat_v2_routes.build_chat_snapshot.assert_awaited_once_with(scope=scope)


@pytest.mark.asyncio
async def test_root_conversation_snapshot_remains_coordinated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = ConversationSnapshotContext(
        scope=cast(Any, SimpleNamespace()),
        conversation=cast(Any, SimpleNamespace()),
        session_refs=[],
        event_store=None,
        cursor_secret="secret",
        queue=cast(Any, SimpleNamespace()),
        state=cast(Any, SimpleNamespace()),
        runtime_input=cast(Any, SimpleNamespace()),
        session_cache=None,
        event_post_processor=cast(Any, None),
        owner_email="owner@example.com",
        conversation_id="conversation-id",
    )
    snapshot = SimpleNamespace(activity_overview=SimpleNamespace(overview_revision="revision-root"))
    build_coordinated = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(
        chat_v2_routes,
        "build_chat_snapshot_coordinated",
        build_coordinated,
    )
    monkeypatch.setattr(
        chat_v2_routes,
        "build_chat_snapshot",
        AsyncMock(side_effect=AssertionError("root snapshot bypassed coordinator")),
    )

    request = cast(Any, SimpleNamespace(app=SimpleNamespace()))
    result = await chat_v2_routes._build_scoped_snapshot(request, context)

    assert result is snapshot
    build_coordinated.assert_awaited_once_with(request.app, context)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_name", "loader_name"),
    [
        ("chat_v2_conversation_activity_overview", "_load_read_context"),
        ("chat_v2_session_activity_overview", "_load_session_context"),
        ("chat_v2_task_step_activity_overview", "_load_task_step_context"),
    ],
)
async def test_activity_overview_routes_forward_explicit_full_detail(
    monkeypatch: pytest.MonkeyPatch,
    route_name: str,
    loader_name: str,
) -> None:
    context = SimpleNamespace()
    expected = SimpleNamespace(detail="full")
    monkeypatch.setattr(chat_v2_routes, loader_name, AsyncMock(return_value=context))
    build_overview = AsyncMock(return_value=expected)
    monkeypatch.setattr(chat_v2_routes, "_build_activity_overview", build_overview)

    result = await getattr(chat_v2_routes, route_name)(
        cast(Any, SimpleNamespace()),
        "scope-id",
        detail="full",
    )

    assert result is expected
    assert build_overview.await_args.args[1] is context
    assert build_overview.await_args.kwargs == {"detail": "full"}


def test_client_performance_contract_is_strict_and_bounded() -> None:
    assert (
        ClientPerformanceRequest.model_validate(
            {"metric": "cached_restore_ms", "duration_ms": 12.5}
        ).duration_ms
        == 12.5
    )
    assert (
        ClientPerformanceRequest.model_validate(
            {
                "metric": "activity_overview_request_aborted_ms",
                "duration_ms": 1.0,
            }
        ).metric
        == "activity_overview_request_aborted_ms"
    )
    for payload in (
        {"metric": "other", "duration_ms": 1.0},
        {"metric": "timeline_fresh_ms", "duration_ms": -1.0},
        {"metric": "timeline_fresh_ms", "duration_ms": 300_001.0},
        {"metric": "timeline_fresh_ms", "duration_ms": float("inf")},
        {"metric": "timeline_fresh_ms", "duration_ms": 1.0, "conversation_id": "forbidden"},
    ):
        with pytest.raises(ValidationError):
            ClientPerformanceRequest.model_validate(payload)


@pytest.mark.anyio
async def test_client_performance_endpoint_requires_session_auth_and_bounds_body() -> None:
    async def stream():
        yield b'{"metric":"timeline_fresh_ms","duration_ms":42.0}'

    request = SimpleNamespace(
        state=SimpleNamespace(
            user=AuthenticatedUser(
                email="user@example.com",
                role="user",
                name="User",
                auth_type="session",
            )
        ),
        headers={"content-length": "51"},
        stream=stream,
    )
    assert await chat_v2_client_performance(cast(Any, request)) is None

    request.headers = {"content-length": "257"}
    with pytest.raises(HTTPException) as exc_info:
        await chat_v2_client_performance(cast(Any, request))
    assert exc_info.value.status_code == 413

    request.state = SimpleNamespace()
    with pytest.raises(HTTPException) as exc_info:
        await chat_v2_client_performance(cast(Any, request))
    assert exc_info.value.status_code == 401


@pytest.mark.anyio
async def test_snapshot_boundary_records_selected_tier_once_after_hydration_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations: list[tuple[str, str]] = []
    context = object()

    async def load_context(_request, _conversation_id):
        return context

    async def fail_after_cache(_app, loaded, *, request_trace):
        assert loaded is context
        request_trace.select("l1")
        raise RuntimeError("attachment hydration failed")

    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load_context)
    monkeypatch.setattr(chat_v2_routes, "build_chat_snapshot_coordinated", fail_after_cache)
    monkeypatch.setattr(
        chat_v2_routes.SNAPSHOT_CACHE_METRICS,
        "request",
        lambda tier, outcome, _seconds: observations.append((tier, outcome)),
    )
    request = SimpleNamespace(app=SimpleNamespace())

    with pytest.raises(RuntimeError, match="attachment hydration failed"):
        await chat_v2_snapshot(cast(Any, request), "conversation-a")

    assert observations == [("l1", "error")]


@pytest.mark.anyio
async def test_snapshot_boundary_records_success_once_after_full_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations: list[tuple[str, str]] = []
    snapshot = object()

    async def load_context(_request, _conversation_id):
        return object()

    async def build_snapshot(_app, _context, *, request_trace):
        request_trace.select("redis")
        return snapshot

    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load_context)
    monkeypatch.setattr(chat_v2_routes, "build_chat_snapshot_coordinated", build_snapshot)
    monkeypatch.setattr(
        chat_v2_routes.SNAPSHOT_CACHE_METRICS,
        "request",
        lambda tier, outcome, _seconds: observations.append((tier, outcome)),
    )

    result = await chat_v2_snapshot(
        cast(Any, SimpleNamespace(app=SimpleNamespace())),
        "conversation-a",
    )

    assert result is snapshot
    assert observations == [("redis", "success")]


@pytest.mark.anyio
async def test_snapshot_rebuilds_unexpected_empty_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = object()
    empty = SimpleNamespace(
        conversation=SimpleNamespace(
            has_message_history=True,
        ),
        timeline=SimpleNamespace(items=[], has_more_before=False),
    )
    rebuilt = SimpleNamespace(
        conversation=empty.conversation,
        timeline=SimpleNamespace(items=[object()], has_more_before=False),
    )
    rebuild = AsyncMock(return_value=rebuilt)

    async def load_context(_request, _conversation_id):
        return context

    async def build_snapshot(_app, loaded, *, request_trace):
        assert loaded is context
        request_trace.select("l1")
        return empty

    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load_context)
    monkeypatch.setattr(chat_v2_routes, "build_chat_snapshot_coordinated", build_snapshot)
    monkeypatch.setattr(chat_v2_routes, "rebuild_chat_snapshot_coordinated", rebuild)

    result = await chat_v2_snapshot(
        cast(Any, SimpleNamespace(app=SimpleNamespace())),
        "conversation-a",
    )

    assert result is rebuilt
    rebuild.assert_awaited_once_with(SimpleNamespace(), context)


@pytest.mark.anyio
async def test_snapshot_accepts_legitimate_empty_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = SimpleNamespace(
        conversation=SimpleNamespace(has_message_history=False),
        timeline=SimpleNamespace(items=[], has_more_before=False),
    )
    rebuild = AsyncMock()

    async def load_context(_request, _conversation_id):
        return object()

    async def build_snapshot(_app, _context, *, request_trace):
        request_trace.select("l1")
        return snapshot

    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load_context)
    monkeypatch.setattr(chat_v2_routes, "build_chat_snapshot_coordinated", build_snapshot)
    monkeypatch.setattr(chat_v2_routes, "rebuild_chat_snapshot_coordinated", rebuild)

    result = await chat_v2_snapshot(
        cast(Any, SimpleNamespace(app=SimpleNamespace())),
        "conversation-a",
    )

    assert result is snapshot
    rebuild.assert_not_awaited()


@pytest.mark.anyio
async def test_snapshot_fails_closed_when_rebuild_remains_inconsistent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inconsistent = SimpleNamespace(
        conversation=SimpleNamespace(has_message_history=True),
        timeline=SimpleNamespace(items=[], has_more_before=False),
    )

    async def load_context(_request, _conversation_id):
        return object()

    async def build_snapshot(_app, _context, *, request_trace):
        request_trace.select("l1")
        return inconsistent

    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load_context)
    monkeypatch.setattr(chat_v2_routes, "build_chat_snapshot_coordinated", build_snapshot)
    rebuild = AsyncMock(return_value=inconsistent)
    sleep = AsyncMock()
    monkeypatch.setattr(
        chat_v2_routes,
        "rebuild_chat_snapshot_coordinated",
        rebuild,
    )
    monkeypatch.setattr(chat_v2_routes.asyncio, "sleep", sleep)

    with pytest.raises(HTTPException) as raised:
        await chat_v2_snapshot(
            cast(Any, SimpleNamespace(app=SimpleNamespace())),
            "conversation-a",
        )

    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "event_store_inconsistent"
    assert rebuild.await_count == len(chat_v2_routes.SNAPSHOT_CONSISTENCY_RETRY_DELAYS_SECONDS)
    assert [call.args[0] for call in sleep.await_args_list] == [0.1, 0.3, 0.6]


@pytest.mark.anyio
async def test_snapshot_retries_until_admitted_history_is_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = object()
    inconsistent = SimpleNamespace(
        conversation=SimpleNamespace(has_message_history=True),
        timeline=SimpleNamespace(items=[], has_more_before=False),
    )
    recovered = SimpleNamespace(
        conversation=inconsistent.conversation,
        timeline=SimpleNamespace(items=[object()], has_more_before=False),
    )
    rebuild = AsyncMock(side_effect=[inconsistent, inconsistent, recovered])
    sleep = AsyncMock()

    async def load_context(_request, _conversation_id):
        return context

    async def build_snapshot(_app, _context, *, request_trace):
        request_trace.select("l1")
        return inconsistent

    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load_context)
    monkeypatch.setattr(chat_v2_routes, "build_chat_snapshot_coordinated", build_snapshot)
    monkeypatch.setattr(chat_v2_routes, "rebuild_chat_snapshot_coordinated", rebuild)
    monkeypatch.setattr(chat_v2_routes.asyncio, "sleep", sleep)

    result = await chat_v2_snapshot(
        cast(Any, SimpleNamespace(app=SimpleNamespace())),
        "conversation-a",
    )

    assert result is recovered
    assert rebuild.await_count == 3
    assert [call.args[0] for call in sleep.await_args_list] == [0.1, 0.3]


@pytest.mark.anyio
async def test_snapshot_boundary_uses_unknown_for_pre_cache_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations: list[tuple[str, str]] = []

    async def fail_context(_request, _conversation_id):
        raise RuntimeError("context failed")

    monkeypatch.setattr(chat_v2_routes, "_load_read_context", fail_context)
    monkeypatch.setattr(
        chat_v2_routes.SNAPSHOT_CACHE_METRICS,
        "request",
        lambda tier, outcome, _seconds: observations.append((tier, outcome)),
    )

    with pytest.raises(RuntimeError, match="context failed"):
        await chat_v2_snapshot(cast(Any, SimpleNamespace(app=SimpleNamespace())), "conversation-a")

    assert observations == [("unknown", "error")]


@pytest.mark.anyio
async def test_snapshot_boundary_records_bypass_once_after_exhausted_fence_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    redis = FakeRedis(clock)
    events = make_cache(Delegate(), redis, clock)
    bound = events.bind(AUTHORITY)
    cache = make_snapshot_cache(events, redis, clock)
    refs = [
        chat_v2_routes.ConversationSessionRef(
            session_id="session-a",
            event_store_session_id="session-a",
            ordinal=0,
            reader=bound,
            authority_token=bound.authority_token,
        )
    ]
    attempts = 0
    observations: list[tuple[str, str]] = []

    async def reject_fence(**_kwargs):
        nonlocal attempts
        attempts += 1
        raise snapshot_cache_module._FenceRejected

    async def load_context(_request, _conversation_id):
        return object()

    async def build_snapshot(_app, _context, *, request_trace: SnapshotRequestTrace):
        result = await cache.get_or_build_result(
            authority_token=bound.authority_token,
            scope_key="conversation:conversation-a",
            session_refs=refs,
            cursor_secret="cursor-secret",
            build=lambda: build_test_snapshot(bound),
            request_trace=request_trace,
        )
        assert result.snapshot is not None
        return result.snapshot

    monkeypatch.setattr(cache, "_coordinate_fill", reject_fence)
    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load_context)
    monkeypatch.setattr(chat_v2_routes, "build_chat_snapshot_coordinated", build_snapshot)
    monkeypatch.setattr(
        chat_v2_routes.SNAPSHOT_CACHE_METRICS,
        "request",
        lambda tier, outcome, _seconds: observations.append((tier, outcome)),
    )

    await chat_v2_snapshot(cast(Any, SimpleNamespace(app=SimpleNamespace())), "conversation-a")

    assert attempts == 3
    assert observations == [("bypass", "success")]
    await cache.aclose()


def test_cursor_secret_uses_app_state_secret() -> None:
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(chat_v2_cursor_secret="s")))

    assert _cursor_secret(cast(Any, request)) == "s"


def test_cursor_secret_fails_closed_when_missing() -> None:
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    with pytest.raises(HTTPException) as exc_info:
        _cursor_secret(cast(Any, request))

    assert exc_info.value.status_code == 500
    detail = cast(dict[str, Any], exc_info.value.detail)
    assert detail["code"] == "cursor_secret_unavailable"


def test_chat_v2_request_paths_do_not_construct_direct_intaris_readers() -> None:
    chat_v2_dir = Path(chat_v2_routes.__file__).parent
    for path in (chat_v2_dir / "routes.py", chat_v2_dir / "sync.py"):
        source = path.read_text(encoding="utf-8")
        assert "IntarisSessionEventStore(" not in source
    sync_source = (chat_v2_dir / "sync.py").read_text(encoding="utf-8")
    assert "_warm_session_cache_entry" not in sync_source
    assert "_IMMUTABLE_WATERMARK_CACHE" not in sync_source
    assert "_IMMUTABLE_WINDOW_CACHE" not in sync_source


@pytest.mark.asyncio
async def test_session_read_refs_bind_each_lineage_to_exact_authority() -> None:
    bound: list[EventStoreAuthority] = []
    authority_tokens = iter(("a" * 64, "b" * 64))
    request = _scoped_request("alice@example.com")
    request.app.state.agent_registry.get = AsyncMock(
        side_effect=lambda agent_id, **_kwargs: SimpleNamespace(
            agent_id=agent_id,
            owner_email=f"{agent_id}@owner.test",
        )
    )

    request.app.state.cached_event_store.bind = lambda authority: (
        bound.append(authority)
        or SimpleNamespace(authority=authority, authority_token=next(authority_tokens))
    )

    first = await _session_read_ref(
        request,
        _session(
            "session-1",
            owner="alice@example.com",
            conversation_id="conv-1",
            agent_id="agent-one",
            previous_session_id="session-previous",
        ),
        user_email="alice@example.com",
        role="root",
        ordinal=0,
    )
    second = await _session_read_ref(
        request,
        _session(
            "session-2",
            owner="alice@example.com",
            conversation_id="conv-1",
            agent_id="agent-two",
        ),
        user_email="alice@example.com",
        role="root",
        ordinal=1,
    )

    assert bound == [
        EventStoreAuthority(
            user_email="alice@example.com",
            agent_id="agent-one",
            agent_owner_email="agent-one@owner.test",
        ),
        EventStoreAuthority(
            user_email="alice@example.com",
            agent_id="agent-two",
            agent_owner_email="agent-two@owner.test",
        ),
    ]
    assert first.reader.authority == bound[0]
    assert second.reader.authority == bound[1]
    assert first.previous_session_id == "session-previous"
    assert second.previous_session_id is None
    assert first.authority_token == "a" * 64
    assert second.authority_token == "b" * 64
    assert "alice@example.com" not in repr((first.authority_token, second.authority_token))
    assert "agent-one" not in repr((first.authority_token, second.authority_token))
    assert "agent-one@owner.test" not in repr((first.authority_token, second.authority_token))


@pytest.mark.anyio
async def test_conversation_sync_and_backfill_forward_fresh_attachment_processor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processor = AsyncMock()
    scope = TimelineScope(
        key="conversation:conversation-a", kind="conversation", conversation_id="conversation-a"
    )
    context = SimpleNamespace(
        scope=scope,
        conversation=object(),
        session_refs=[],
        event_store=object(),
        cursor_secret="secret",
        queue=object(),
        state=object(),
        runtime_input=object(),
        session_cache=object(),
        event_post_processor=processor,
    )
    sync_response = ChatSyncResponse(
        projection_version=PROJECTION_VERSION,
        scope=scope,
        cursor_before="cursor",
        cursor_after="cursor",
        server_time="2026-10-28T00:00:00Z",
    )
    timeline_response = TimelineBackfillResponse(
        projection_version=PROJECTION_VERSION,
        scope=scope,
        server_time="2026-10-28T00:00:00Z",
    )
    request = cast(Any, _scoped_request("alice@example.com"))
    load = AsyncMock(return_value=context)
    build_sync = AsyncMock(return_value=sync_response)
    build_timeline = AsyncMock(return_value=timeline_response)
    monkeypatch.setattr(chat_v2_routes, "_load_read_context", load)
    monkeypatch.setattr(chat_v2_routes, "build_chat_sync_response", build_sync)
    monkeypatch.setattr(
        chat_v2_routes,
        "build_timeline_backfill_response",
        build_timeline,
    )

    assert (
        await chat_v2_routes.chat_v2_sync(
            request,
            "conversation-a",
            "cursor",
            500,
        )
        is sync_response
    )
    assert (
        await chat_v2_routes.chat_v2_timeline(
            request,
            "conversation-a",
            None,
            200,
        )
        is timeline_response
    )
    assert build_sync.await_args.kwargs["event_post_processor"] is processor
    assert build_timeline.await_args.kwargs["event_post_processor"] is processor


@pytest.mark.asyncio
async def test_session_read_ref_rejects_authority_user_mismatch_before_binding() -> None:
    request = _scoped_request("alice@example.com")
    request.app.state.cached_event_store.bind = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await _session_read_ref(
            request,
            _session("session-1", owner="bob@example.com", conversation_id="conv-1"),
            user_email="alice@example.com",
            role="root",
            ordinal=0,
        )

    assert exc_info.value.detail["code"] == "event_store_authority_unavailable"
    request.app.state.cached_event_store.bind.assert_not_called()


def test_retry_completion_marker_ignores_unrelated_completed_events() -> None:
    tool_event = SimpleNamespace(
        type="tool_result",
        data={"turn_id": "turn-1", "status": "completed"},
    )
    turn_event = SimpleNamespace(
        type="lifecycle",
        data={"turn_id": "turn-1", "event": "turn_completed"},
    )

    assert chat_v2_routes._is_completed_turn_marker(cast(Any, tool_event)) is False
    assert chat_v2_routes._is_completed_turn_marker(cast(Any, turn_event)) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("attachment_lost", [False, True])
async def test_send_message_claims_transaction_and_submits_once(
    monkeypatch: pytest.MonkeyPatch,
    attachment_lost: bool,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)
    tx = _tx("txn-1")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, True

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        tx.error = kwargs.get("error")
        return tx

    async def _mark(*_args: object, **_kwargs: object) -> None:
        assert scheduler.submitted == []
        if attachment_lost:
            raise ValueError("Attachment is no longer available")
        return None

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)
    monkeypatch.setattr(chat_v2_routes, "_mark_attachments_attached", _mark)

    if attachment_lost:
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as error:
            await chat_v2_send_message(
                cast(Any, request),
                "conv-1",
                "txn-1",
                SendMessageV2Request(client_message_id="client-1", content="hello"),
            )
        assert error.value.status_code == 409
        assert scheduler.submitted == []
        assert tx.status == "failed"
        return
    response = await chat_v2_send_message(
        cast(Any, request),
        "conv-1",
        "txn-1",
        SendMessageV2Request(client_message_id="client-1", content="hello"),
    )

    assert response.status == "accepted"
    assert scheduler.submitted == [
        {
            "conversation_id": "conv-1",
            "content": "hello",
            "client_message_id": "client-1",
            "chat_mode": None,
            "idempotency_scope": "chat-v2:conv-1:user@test.com",
            "idempotency_key": "txn-1",
        }
    ]


@pytest.mark.asyncio
async def test_send_message_rejects_known_system_slash_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)

    with pytest.raises(HTTPException) as exc_info:
        await chat_v2_send_message(
            request,
            "conv-1",
            "txn-1",
            SendMessageV2Request(
                client_message_id="msg-1",
                content="/plan investigate this",
            ),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "slash_command_not_supported"
    assert scheduler.submitted == []


@pytest.mark.asyncio
async def test_send_message_accepts_unknown_slash_prefixed_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)
    tx = _tx("txn-1")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, True

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        tx.error = kwargs.get("error")
        return tx

    async def _mark(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)
    monkeypatch.setattr(chat_v2_routes, "_mark_attachments_attached", _mark)

    response = await chat_v2_send_message(
        request,
        "conv-1",
        "txn-1",
        SendMessageV2Request(
            client_message_id="msg-1",
            content="/not-a-command should be plain text",
        ),
    )

    assert response.status == "accepted"
    assert scheduler.submitted == [
        {
            "conversation_id": "conv-1",
            "content": "/not-a-command should be plain text",
            "client_message_id": "msg-1",
            "chat_mode": None,
            "idempotency_scope": "chat-v2:conv-1:user@test.com",
            "idempotency_key": "txn-1",
        }
    ]


@pytest.mark.asyncio
async def test_send_message_duplicate_replays_without_submit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)
    payload = SendMessageV2Request(client_message_id="client-1", content="hello")
    payload_hash = chat_v2_routes._payload_hash(
        "send_message",
        {
            "content": payload.content,
            "attachments": [],
            "client_message_id": payload.client_message_id,
            "chat_mode": payload.chat_mode,
        },
    )
    tx = _tx(
        "txn-1",
        payload_hash=payload_hash,
        result={
            "status": "accepted",
            "client_txn_id": "txn-1",
            "client_message_id": "client-1",
            "conversation_id": "conv-1",
            "server_time": "2026-01-01T00:00:00+00:00",
        },
    )

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, False

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)

    response = await chat_v2_send_message(cast(Any, request), "conv-1", "txn-1", payload)

    assert response.status == "duplicate"
    assert scheduler.submitted == []


@pytest.mark.asyncio
async def test_send_message_duplicate_pending_reconciles_durable_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)
    payload = SendMessageV2Request(client_message_id="client-1", content="hello")
    tx = _tx(
        "txn-1",
        payload_hash=chat_v2_routes._payload_hash(
            "send_message",
            {
                "content": payload.content,
                "attachments": [],
                "client_message_id": payload.client_message_id,
                "chat_mode": payload.chat_mode,
            },
        ),
        status="pending",
    )

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, False

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        return tx

    async def _mark(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)
    monkeypatch.setattr(chat_v2_routes, "_mark_attachments_attached", _mark)

    response = await chat_v2_send_message(
        cast(Any, request),
        "conv-1",
        "txn-1",
        payload,
    )

    assert response.status == "accepted"
    assert tx.status == "accepted"
    assert len(scheduler.submitted) == 1
    assert scheduler.submitted[0]["idempotency_scope"] == "chat-v2:conv-1:user@test.com"
    assert scheduler.submitted[0]["idempotency_key"] == "txn-1"


@pytest.mark.asyncio
async def test_send_message_duplicate_failed_replays_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)
    payload = SendMessageV2Request(client_message_id="client-1", content="hello")
    tx = _tx(
        "txn-1",
        payload_hash=chat_v2_routes._payload_hash(
            "send_message",
            {
                "content": payload.content,
                "attachments": [],
                "client_message_id": payload.client_message_id,
                "chat_mode": payload.chat_mode,
            },
        ),
        status="failed",
        error={"code": "queue_full", "message": "Queue is full"},
    )

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, False

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)

    with pytest.raises(HTTPException) as exc_info:
        await chat_v2_send_message(cast(Any, request), "conv-1", "txn-1", payload)

    assert exc_info.value.status_code == 429
    detail = cast(dict[str, Any], exc_info.value.detail)
    assert detail["code"] == "queue_full"
    assert scheduler.submitted == []


@pytest.mark.asyncio
async def test_send_message_failed_retry_preserves_unknown_error_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler(error=TurnError("session_creation_failed", "Session failed", False))
    request = _request(scheduler)
    tx = _tx("txn-1", status="pending")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, True

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        tx.error = kwargs.get("error")
        return tx

    async def _mark(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)
    monkeypatch.setattr(chat_v2_routes, "_mark_attachments_attached", _mark)

    with pytest.raises(HTTPException) as first_exc:
        await chat_v2_send_message(
            cast(Any, request),
            "conv-1",
            "txn-1",
            SendMessageV2Request(client_message_id="client-1", content="hello"),
        )

    assert first_exc.value.status_code == 500
    assert tx.status == "failed"
    assert tx.error == {
        "code": "session_creation_failed",
        "message": "Session failed",
        "http_status": 500,
    }

    with pytest.raises(HTTPException) as retry_exc:
        chat_v2_routes._ensure_replayable_transaction(tx, tx.payload_hash)

    assert retry_exc.value.status_code == first_exc.value.status_code
    detail = cast(dict[str, Any], retry_exc.value.detail)
    assert detail["code"] == "session_creation_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("durable_queued", "expected_queue_id"),
    [(True, "dtr-1"), (None, "queue-1")],
)
async def test_send_message_records_queued_status(
    monkeypatch: pytest.MonkeyPatch,
    durable_queued: bool | None,
    expected_queue_id: str,
) -> None:
    scheduler = _Scheduler(
        queued=[{"queue_id": "queue-1", "client_message_id": "client-1"}],
        durable_queued=durable_queued,
    )
    request = _request(scheduler)
    tx = _tx("txn-1")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, True

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        return tx

    async def _mark(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)
    monkeypatch.setattr(chat_v2_routes, "_mark_attachments_attached", _mark)

    response = await chat_v2_send_message(
        cast(Any, request),
        "conv-1",
        "txn-1",
        SendMessageV2Request(client_message_id="client-1", content="hello"),
    )

    assert response.status == "queued"
    assert response.queue_id == expected_queue_id
    assert tx.status == "queued"


@pytest.mark.asyncio
async def test_send_message_accepts_durable_fifo_head_still_staged_as_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler(
        queued=[{"queue_id": "dtr-1", "client_message_id": "client-1"}],
        durable_queued=False,
    )
    request = _request(scheduler)
    tx = _tx("txn-1")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, True

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        return tx

    async def _mark(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)
    monkeypatch.setattr(chat_v2_routes, "_mark_attachments_attached", _mark)

    response = await chat_v2_send_message(
        cast(Any, request),
        "conv-1",
        "txn-1",
        SendMessageV2Request(client_message_id="client-1", content="hello"),
    )

    assert response.status == "accepted"
    assert response.queue_id is None
    assert tx.status == "accepted"


@pytest.mark.asyncio
async def test_send_message_conflicting_retry_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)
    tx = _tx("txn-1", payload_hash="different")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, False

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)

    with pytest.raises(HTTPException) as exc_info:
        await chat_v2_send_message(
            cast(Any, request),
            "conv-1",
            "txn-1",
            SendMessageV2Request(client_message_id="client-1", content="hello"),
        )

    assert exc_info.value.status_code == 409
    detail = cast(dict[str, Any], exc_info.value.detail)
    assert detail["code"] == "client_txn_conflict"
    assert scheduler.submitted == []


@pytest.mark.asyncio
async def test_cancel_turn_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = _Scheduler(cancelled=True)
    request = _request(scheduler)
    tx = _tx("cancel-1")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, True

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        return tx

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)

    response = await chat_v2_cancel_turn(
        cast(Any, request),
        "conv-1",
        ControlMutationV2Request(client_txn_id="cancel-1"),
    )

    assert response.status == "cancelled"
    assert response.runtime is not None
    assert response.runtime.active_turn is not None
    assert response.runtime.active_turn.status == "cancelling"
    assert scheduler.cancel_calls == [("conv-1", False)]


@pytest.mark.asyncio
async def test_delete_queued_message_replays_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)
    payload_hash = chat_v2_routes._payload_hash("delete_queued_message", {"queue_id": "queue-1"})
    tx = _tx(
        "delete-1",
        operation="delete_queued_message",
        payload_hash=payload_hash,
        result={
            "conversation_id": "conv-1",
            "client_txn_id": "delete-1",
            "status": "deleted",
            "queue": {"messages": [], "queued_count": 0},
            "server_time": "2026-01-01T00:00:00+00:00",
        },
    )

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, False

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)

    response = await chat_v2_delete_queued_message(
        cast(Any, request),
        "conv-1",
        "queue-1",
        client_txn_id="delete-1",
    )

    assert response.status == "duplicate"
    assert scheduler.deleted == []


@pytest.mark.asyncio
async def test_update_queued_message_updates_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler(
        queued=[
            {
                "queue_id": "queue-1",
                "client_message_id": "client-1",
                "content": "old",
                "attachments": [],
                "created_at": None,
                "updated_at": None,
            }
        ]
    )
    request = _request(scheduler)
    tx = _tx("update-1")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, True

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        tx.error = kwargs.get("error")
        return tx

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)

    response = await chat_v2_update_queued_message(
        cast(Any, request),
        "conv-1",
        "queue-1",
        QueueUpdateV2Request(client_txn_id="update-1", content=" updated "),
    )

    assert response.status == "updated"
    assert scheduler.updated == [("conv-1", "queue-1", "updated")]
    assert response.queue.queued_count == 1
    assert response.queue.messages[0].content == "updated"


@pytest.mark.asyncio
async def test_update_queued_message_replays_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler()
    request = _request(scheduler)
    payload_hash = chat_v2_routes._payload_hash(
        "update_queued_message",
        {"queue_id": "queue-1", "content": "updated"},
    )
    tx = _tx(
        "update-1",
        operation="update_queued_message",
        payload_hash=payload_hash,
        result={
            "conversation_id": "conv-1",
            "client_txn_id": "update-1",
            "status": "updated",
            "queue": {
                "messages": [
                    {
                        "queue_id": "queue-1",
                        "content": "updated",
                        "attachments": [],
                        "position": 0,
                    }
                ],
                "queued_count": 1,
            },
            "server_time": "2026-01-01T00:00:00+00:00",
        },
    )

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, False

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)

    response = await chat_v2_update_queued_message(
        cast(Any, request),
        "conv-1",
        "queue-1",
        QueueUpdateV2Request(client_txn_id="update-1", content="updated"),
    )

    assert response.status == "duplicate"
    assert scheduler.updated == []
    assert response.queue.messages[0].content == "updated"


@pytest.mark.asyncio
async def test_update_queued_message_returns_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _Scheduler(update_result=None)
    request = _request(scheduler)
    tx = _tx("update-1")

    async def _require(_request: object, conversation_id: str) -> tuple[Any, Any]:
        return SimpleNamespace(email="user@test.com"), SimpleNamespace(
            conversation_id=conversation_id
        )

    async def _claim(*_args: object, **_kwargs: object) -> tuple[Any, bool]:
        return tx, True

    async def _complete(_request: object, _transaction_id: str, **kwargs: object) -> Any:
        tx.status = kwargs["status"]
        tx.result = kwargs.get("result")
        tx.error = kwargs.get("error")
        return tx

    monkeypatch.setattr(chat_v2_routes, "_require_mutable_conversation", _require)
    monkeypatch.setattr(chat_v2_routes, "_claim_transaction", _claim)
    monkeypatch.setattr(chat_v2_routes, "_complete_transaction", _complete)

    with pytest.raises(HTTPException) as exc_info:
        await chat_v2_update_queued_message(
            cast(Any, request),
            "conv-1",
            "missing",
            QueueUpdateV2Request(client_txn_id="update-1", content="updated"),
        )

    assert exc_info.value.status_code == 404
    assert scheduler.updated == [("conv-1", "missing", "updated")]


@pytest.mark.asyncio
async def test_session_snapshot_route_denies_cross_user_and_preserves_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _scoped_request("alice@example.com")
    session_row = _session("session-1", owner="bob@example.com", conversation_id="conv-1")
    conversation_row = _conversation("conv-1", owner="bob@example.com")
    _patch_scope_queries(monkeypatch, session_row=session_row, conversation_row=conversation_row)

    with pytest.raises(HTTPException) as exc_info:
        await chat_v2_session_snapshot(request, "session-1")

    assert exc_info.value.status_code == 403

    monkeypatch.setattr(chat_v2_routes, "_build_scoped_snapshot", _return_context_scope)
    request = _scoped_request("bob@example.com")
    result = await chat_v2_session_snapshot(request, "session-1")
    assert result.key == "session:session-1"
    assert result.conversation_id == "conv-1"
    assert result.session_id == "session-1"


@pytest.mark.asyncio
async def test_session_context_rejects_session_conversation_owner_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _scoped_request("alice@example.com")
    session_row = _session("session-1", owner="alice@example.com", conversation_id="conv-1")
    conversation_row = _conversation("conv-1", owner="bob@example.com")
    _patch_scope_queries(monkeypatch, session_row=session_row, conversation_row=conversation_row)

    with pytest.raises(HTTPException) as exc_info:
        await _load_session_context(request, "session-1")

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("lifecycle", ["active", "recoverable", "terminal"])
async def test_child_session_context_resolves_complete_lineage_from_successor(
    monkeypatch: pytest.MonkeyPatch,
    lifecycle: str,
) -> None:
    request = _scoped_request("alice@example.com")
    original = _session(
        "child-original",
        owner="alice@example.com",
        conversation_id="conv-1",
        parent_session_id="root-1",
    )
    original.status = "completed"
    successor = _session(
        "child-successor",
        owner="alice@example.com",
        conversation_id="conv-1",
        parent_session_id="root-1",
    )
    successor.previous_session_id = original.session_id
    successor.status = "completed"
    conversation_row = _conversation("conv-1", owner="alice@example.com")
    _patch_scope_queries(
        monkeypatch,
        session_row=successor,
        conversation_row=conversation_row,
    )

    async def get_child_chain(
        _session: Any, _session_id: str, *, include_root: bool
    ) -> tuple[list[Any], bool]:
        assert include_root is True
        return [original, successor], False

    async def session_read_ref(
        _request: Any,
        row: Any,
        **_kwargs: Any,
    ) -> str:
        return row.session_id

    original.intaris_session_id = "intaris-original"
    successor.intaris_session_id = "intaris-successor"
    request.app.state.turn_scheduler = SimpleNamespace(
        active_turn_checkpoint=lambda _: None,
        durable_runtime_context=AsyncMock(
            return_value={
                "session_id": original.session_id,
                "running": None
                if lifecycle == "terminal"
                else {
                    "turn_id": "turn-rotated",
                    "session_id": original.session_id,
                    "status": "waiting" if lifecycle == "recoverable" else "running",
                },
                "authority": RuntimeAuthority(
                    direct_request_id="request-rotated",
                    turn_id="turn-rotated",
                    fencing_token=4,
                    lifecycle=lifecycle,
                ),
                "pending_user_message": None
                if lifecycle == "terminal"
                else {
                    "request_id": "request-rotated",
                    "content": "Continue after rotation",
                },
            }
        ),
    )

    monkeypatch.setattr(chat_v2_routes, "get_child_session_continuation_chain", get_child_chain)
    monkeypatch.setattr(chat_v2_routes, "_session_read_ref", session_read_ref)

    context = await _load_session_context(request, successor.session_id)

    assert context["session_refs"] == [
        "child-original",
        "child-successor",
    ]
    assert context["scope"].key == "session:child-successor"
    assert context["scope"].session_id == "child-successor"
    assert context["scope"].status == "completed"
    runtime = context["runtime_input"]
    assert runtime.authority.lifecycle == lifecycle
    assert (runtime.active_turn is not None) == (lifecycle != "terminal")
    assert len(runtime.volatile_items) == (0 if lifecycle == "terminal" else 1)


@pytest.mark.asyncio
async def test_child_session_context_clears_unrelated_active_runtime_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _scoped_request("alice@example.com")
    child = _session(
        "child-completed",
        owner="alice@example.com",
        conversation_id="conv-1",
        parent_session_id="root-1",
    )
    child.status = "completed"
    conversation_row = _conversation("conv-1", owner="alice@example.com")
    _patch_scope_queries(
        monkeypatch,
        session_row=child,
        conversation_row=conversation_row,
    )

    request.app.state.turn_scheduler = SimpleNamespace(
        active_turn_checkpoint=lambda _: None,
        durable_runtime_context=AsyncMock(
            return_value={
                "session_id": "session-current",
                "running": {
                    "turn_id": "turn-current",
                    "session_id": "session-current",
                    "status": "running",
                },
                "authority": RuntimeAuthority(
                    direct_request_id="request-current",
                    turn_id="turn-current",
                    fencing_token=3,
                    lifecycle="active",
                ),
                "pending_user_message": {
                    "request_id": "request-current",
                    "content": "Latest parent user message",
                },
            }
        ),
    )

    context = await _load_session_context(request, child.session_id)
    scoped_runtime = context["runtime_input"]

    assert scoped_runtime.runtime_revision == 0
    assert scoped_runtime.active_turn is None
    assert scoped_runtime.authority is None
    assert scoped_runtime.volatile_items == []
    assert runtime_overlay_from_input(scoped_runtime).has_active_turn is False


@pytest.mark.asyncio
@pytest.mark.parametrize("route_kind", ["snapshot", "timeline"])
async def test_session_routes_reject_ambiguous_or_truncated_lineage(
    monkeypatch: pytest.MonkeyPatch,
    route_kind: str,
) -> None:
    request = _scoped_request("alice@example.com")
    session_row = _session(
        "child",
        owner="alice@example.com",
        conversation_id="conv-1",
        parent_session_id="root",
    )
    conversation_row = _conversation("conv-1", owner="alice@example.com")
    _patch_scope_queries(
        monkeypatch,
        session_row=session_row,
        conversation_row=conversation_row,
    )

    async def invalid_chain(
        _session: Any, _session_id: str, *, include_root: bool
    ) -> tuple[list[Any], bool]:
        assert include_root is True
        return [session_row], True

    build_snapshot = AsyncMock()
    build_backfill = AsyncMock()
    monkeypatch.setattr(chat_v2_routes, "get_child_session_continuation_chain", invalid_chain)
    monkeypatch.setattr(chat_v2_routes, "_build_scoped_snapshot", build_snapshot)
    monkeypatch.setattr(chat_v2_routes, "_build_scoped_backfill", build_backfill)

    with pytest.raises(HTTPException) as exc_info:
        if route_kind == "snapshot":
            await chat_v2_session_snapshot(request, session_row.session_id)
        else:
            await chat_v2_session_timeline(request, session_row.session_id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {
        "code": "session_lineage_conflict",
        "message": "Session continuation lineage is ambiguous or incomplete",
        "details": None,
    }
    build_snapshot.assert_not_awaited()
    build_backfill.assert_not_awaited()


@pytest.mark.asyncio
async def test_task_step_route_denies_task_owner_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _scoped_request("alice@example.com")
    step = SimpleNamespace(
        step_run_id="step-1",
        task_id="task-1",
        session_id="session-1",
        conversation_id="conv-1",
        step_name="build",
        attempt_number=1,
        status="running",
    )
    _patch_scope_queries(
        monkeypatch,
        step_run=step,
        task=SimpleNamespace(task_id="task-1", created_by="bob@example.com"),
        session_row=_session("session-1", owner="alice@example.com", conversation_id="conv-1"),
        conversation_row=_conversation("conv-1", owner="alice@example.com"),
    )

    with pytest.raises(HTTPException) as exc_info:
        await chat_v2_task_step_snapshot(request, "step-1")

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_session_id", [None, "session-parent"])
async def test_task_step_context_preserves_previous_session_lineage(
    monkeypatch: pytest.MonkeyPatch,
    parent_session_id: str | None,
) -> None:
    request = _scoped_request("alice@example.com")
    step = SimpleNamespace(
        step_run_id="step-1",
        task_id="task-1",
        session_id="session-1",
        conversation_id="conv-1",
        step_name="build",
        attempt_number=2,
        status="completed",
    )
    original = _session(
        "session-original",
        owner="alice@example.com",
        conversation_id="conv-1",
        parent_session_id=parent_session_id,
    )
    successor = _session(
        "session-1",
        owner="alice@example.com",
        conversation_id="conv-1",
        parent_session_id=parent_session_id,
    )
    successor.previous_session_id = original.session_id
    _patch_scope_queries(
        monkeypatch,
        step_run=step,
        task=SimpleNamespace(task_id="task-1", created_by="alice@example.com"),
        session_row=successor,
        conversation_row=_conversation("conv-1", owner="alice@example.com"),
    )

    async def get_child_chain(
        _session: Any, _session_id: str, *, include_root: bool
    ) -> tuple[list[Any], bool]:
        assert include_root is True
        return [original, successor], False

    async def session_read_ref(
        _request: Any,
        row: Any,
        **_kwargs: Any,
    ) -> str:
        return row.session_id

    monkeypatch.setattr(chat_v2_routes, "get_child_session_continuation_chain", get_child_chain)
    monkeypatch.setattr(chat_v2_routes, "_session_read_ref", session_read_ref)

    context = await _load_task_step_context(request, "step-1")
    assert context["scope"].parent_session_id == parent_session_id
    assert context["scope"].session_id == "session-1"
    assert context["session_refs"] == ["session-original", "session-1"]


@pytest.mark.asyncio
async def test_task_step_context_uses_linked_session_conversation_when_step_is_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _scoped_request("alice@example.com")
    step = SimpleNamespace(
        step_run_id="step-1",
        task_id="task-1",
        session_id="session-1",
        conversation_id=None,
        step_name="build",
        attempt_number=1,
        status="running",
    )
    _patch_scope_queries(
        monkeypatch,
        step_run=step,
        task=SimpleNamespace(task_id="task-1", created_by="alice@example.com"),
        session_row=_session("session-1", owner="alice@example.com", conversation_id="conv-1"),
        conversation_row=_conversation("conv-1", owner="alice@example.com"),
    )

    context = await _load_task_step_context(request, "step-1")

    assert context["scope"].conversation_id == "conv-1"
    assert context["scope"].session_id == "session-1"


@pytest.mark.asyncio
async def test_task_step_context_allows_missing_stream_without_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _scoped_request("alice@example.com")
    step = SimpleNamespace(
        step_run_id="step-1",
        task_id="task-1",
        session_id=None,
        conversation_id=None,
        step_name="build",
        attempt_number=1,
        status="pending",
    )
    _patch_scope_queries(
        monkeypatch,
        step_run=step,
        task=SimpleNamespace(task_id="task-1", created_by="alice@example.com"),
    )

    context = await _load_task_step_context(request, "step-1")

    assert context["scope"].conversation_id is None
    assert context["scope"].missing_stream is True
    assert context["session_refs"] == []


@pytest.mark.asyncio
async def test_task_step_snapshot_explicitly_marks_missing_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _scoped_request("alice@example.com")
    step = SimpleNamespace(
        step_run_id="step-1",
        task_id="task-1",
        session_id=None,
        conversation_id="conv-1",
        step_name="build",
        attempt_number=1,
        status="pending",
    )
    _patch_scope_queries(
        monkeypatch,
        step_run=step,
        task=SimpleNamespace(task_id="task-1", created_by="alice@example.com"),
        conversation_row=_conversation("conv-1", owner="alice@example.com"),
    )
    monkeypatch.setattr(chat_v2_routes, "_build_scoped_snapshot", _return_context_scope)

    result = await chat_v2_task_step_snapshot(request, "step-1")
    assert result.missing_stream is True
    assert result.kind == "task_step"


@pytest.mark.asyncio
async def test_task_step_tool_output_prefers_final_result_in_authorized_step_session() -> None:
    request = _scoped_request("alice@example.com")
    request.app.state.turn_scheduler = None
    request.app.state.tool_output_store = None

    class _EventStore:
        async def read_session_events(self, **kwargs: Any) -> Any:
            assert kwargs["session_id"] == "intaris-historical-step"
            return SimpleNamespace(
                events=[
                    SimpleNamespace(
                        type="tool_call",
                        data={
                            "call_id": "call-historical",
                            "result": "stale preview",
                        },
                    ),
                    SimpleNamespace(
                        type="tool_result",
                        data={
                            "call_id": "call-historical",
                            "result": "historical full output",
                            "status": "completed",
                        },
                    ),
                ],
                has_more_before=False,
                first_seq=1,
            )

    context = {
        "scope": SimpleNamespace(
            kind="task_step",
            conversation_id="conv-1",
            session_id="session-historical-step",
            step_run_id="step-historical",
        ),
        "session_refs": [
            SimpleNamespace(
                session_id="session-historical-step",
                event_store_session_id="intaris-historical-step",
            )
        ],
        "event_store": _EventStore(),
    }
    result = await _scoped_tool_output_page(
        request,
        context=context,
        call_id="call-historical",
        offset=0,
        limit=200,
        latest=False,
    )

    assert result.conversation_id == "conv-1"
    assert result.session_id == "session-historical-step"
    assert result.content == "historical full output"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_kind", ["session", "task_step"])
async def test_scoped_tool_output_finds_call_beyond_ten_thousand_events(
    scope_kind: str,
) -> None:
    request = _scoped_request("alice@example.com")
    request.app.state.turn_scheduler = None
    request.app.state.tool_output_store = None

    class _LongEventStore:
        pages = 0

        async def read_session_events(self, **kwargs: Any) -> Any:
            self.pages += 1
            found = self.pages == 22
            return SimpleNamespace(
                events=[
                    SimpleNamespace(
                        type="tool_result",
                        data={
                            "call_id": "call-old",
                            "result": "older than 10k events",
                            "status": "completed",
                        },
                    )
                ]
                if found
                else [
                    SimpleNamespace(
                        type="message",
                        data={"index": (self.pages - 1) * 500 + index},
                    )
                    for index in range(500)
                ],
                has_more_before=not found,
                first_seq=max(1, 20_000 - self.pages * 500),
            )

    event_store = _LongEventStore()
    context = {
        "scope": SimpleNamespace(kind=scope_kind, conversation_id="conv-1"),
        "session_refs": [
            SimpleNamespace(session_id="session-old", event_store_session_id="intaris-old")
        ],
        "event_store": event_store,
    }
    result = await _scoped_tool_output_page(
        request,
        context=context,
        call_id="call-old",
        offset=0,
        limit=1000,
        latest=False,
    )
    assert result.content == "older than 10k events"
    assert event_store.pages == 22


@pytest.mark.asyncio
async def test_scoped_tool_output_authorizes_recovery_id_and_reads_saved_key() -> None:
    request = _scoped_request("alice@example.com")
    request.app.state.turn_scheduler = None
    request.app.state.tool_output_store = SimpleNamespace(
        read=AsyncMock(
            return_value=SimpleNamespace(
                content="saved output",
                offset=1,
                limit=1000,
                has_more=False,
                total_lines=1,
            )
        )
    )

    class _EventStore:
        async def read_session_events(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                events=[
                    SimpleNamespace(
                        type="tool_result",
                        data={
                            "call_id": "call_orig",
                            "recovery_call_id": "call_saved",
                            "result": "preview",
                            "has_full_output": True,
                        },
                    )
                ],
                has_more_before=False,
                first_seq=1,
            )

    context = {
        "scope": SimpleNamespace(conversation_id="conv-1"),
        "session_refs": [
            SimpleNamespace(session_id="session-1", event_store_session_id="intaris-1")
        ],
        "event_store": _EventStore(),
    }
    result = await _scoped_tool_output_page(
        request,
        context=context,
        call_id="call_saved",
        offset=0,
        limit=1000,
        latest=False,
    )
    assert result.call_id == "call_saved"
    assert result.content == "saved output"
    request.app.state.tool_output_store.read.assert_awaited_once_with(
        "call_saved", conversation_id="conv-1", offset=1, limit=1000
    )


@pytest.mark.asyncio
async def test_scoped_tool_output_denies_call_from_other_session() -> None:
    request = _scoped_request("alice@example.com")
    request.app.state.turn_scheduler = None
    request.app.state.tool_output_store = SimpleNamespace(read=AsyncMock())

    class _EventStore:
        async def read_session_events(self, **kwargs: Any) -> Any:
            return SimpleNamespace(events=[], has_more_before=False, first_seq=None)

    context = {
        "scope": SimpleNamespace(conversation_id="conv-1"),
        "session_refs": [
            SimpleNamespace(session_id="session-1", event_store_session_id="intaris-1")
        ],
        "event_store": _EventStore(),
    }
    with pytest.raises(HTTPException) as exc_info:
        await _scoped_tool_output_page(
            request,
            context=context,
            call_id="call-other-session",
            offset=0,
            limit=1000,
            latest=False,
        )
    assert exc_info.value.status_code == 404
    request.app.state.tool_output_store.read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "argument"),
    [
        (chat_v2_session_sync, "session-1"),
        (chat_v2_session_timeline, "session-1"),
        (chat_v2_task_step_sync, "step-1"),
        (chat_v2_task_step_timeline, "step-1"),
    ],
)
async def test_scoped_route_rejects_cursor_from_different_scope(
    monkeypatch: pytest.MonkeyPatch,
    route: Any,
    argument: str,
) -> None:
    request = _scoped_request("alice@example.com")
    session_row = _session("session-1", owner="alice@example.com", conversation_id="conv-1")
    conversation_row = _conversation("conv-1", owner="alice@example.com")
    step = SimpleNamespace(
        step_run_id="step-1",
        task_id="task-1",
        session_id="session-1",
        conversation_id="conv-1",
        step_name="build",
        attempt_number=1,
        status="running",
    )
    _patch_scope_queries(
        monkeypatch,
        session_row=session_row,
        conversation_row=conversation_row,
        step_run=step,
        task=SimpleNamespace(task_id="task-1", created_by="alice@example.com"),
    )

    wrong_cursor = _cursor("conversation:other-conversation")
    if route in (chat_v2_session_sync, chat_v2_task_step_sync):
        with pytest.raises(HTTPException) as exc_info:
            await route(request, argument, wrong_cursor, limit=1)
    else:
        with pytest.raises(HTTPException) as exc_info:
            await route(request, argument, before=wrong_cursor, limit=1)
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "cursor_invalid"


def _request(scheduler: object) -> SimpleNamespace:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler)))


def _scoped_request(email: str) -> SimpleNamespace:
    reader = SimpleNamespace(
        read_session_events=AsyncMock(),
        read_session_high_watermark=AsyncMock(),
        authority_token="c" * 64,
    )
    return SimpleNamespace(
        state=SimpleNamespace(user=AuthenticatedUser(email=email, role="user")),
        app=SimpleNamespace(
            state=SimpleNamespace(
                chat_v2_cursor_secret="route-test-secret",
                providers=SimpleNamespace(guardrails=SimpleNamespace()),
                session_factory=lambda: _SessionContext(),
                turn_scheduler=None,
                session_cache=None,
                agent_registry=SimpleNamespace(
                    get=AsyncMock(
                        return_value=SimpleNamespace(
                            agent_id="agent",
                            owner_email=email,
                        )
                    )
                ),
                cached_event_store=SimpleNamespace(bind=lambda _authority: reader),
            )
        ),
    )


def _session(
    session_id: str,
    *,
    owner: str,
    conversation_id: str,
    parent_session_id: str | None = None,
    previous_session_id: str | None = None,
    agent_id: str = "agent",
    activity_scope_id: str = "scope-1",
) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        user_email=owner,
        conversation_id=conversation_id,
        parent_session_id=parent_session_id,
        previous_session_id=previous_session_id,
        activity_scope_id=activity_scope_id,
        intaris_session_id=session_id,
        delegation_task="delegation",
        agent_id=agent_id,
        status="active",
        completion_reason=None,
    )


def _conversation(conversation_id: str, *, owner: str) -> SimpleNamespace:
    return SimpleNamespace(
        conversation_id=conversation_id,
        user_email=owner,
        agent_id="agent",
        title="Conversation",
        status="active",
        active_session_id="session-1",
    )


def _patch_scope_queries(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_row: Any | None = None,
    conversation_row: Any | None = None,
    step_run: Any | None = None,
    task: Any | None = None,
) -> None:
    async def get_session(_session: Any, session_id: str) -> Any:
        return (
            session_row
            if session_row is not None and session_row.session_id == session_id
            else None
        )

    async def get_conversation(_session: Any, conversation_id: str) -> Any:
        return (
            conversation_row
            if conversation_row is not None and conversation_row.conversation_id == conversation_id
            else None
        )

    async def get_step(_session: Any, _step_run_id: str) -> Any:
        return step_run

    async def get_child_chain(
        _session: Any, session_id: str, *, include_root: bool
    ) -> tuple[list[Any], bool]:
        assert include_root is True
        return (
            [session_row]
            if session_row is not None and session_row.session_id == session_id
            else []
        ), False

    async def get_task(_session: Any, _task_id: str) -> Any:
        return task

    monkeypatch.setattr(chat_v2_routes, "get_session_row", get_session)
    monkeypatch.setattr(chat_v2_routes, "get_conversation", get_conversation)
    monkeypatch.setattr(chat_v2_routes, "get_child_session_continuation_chain", get_child_chain)
    monkeypatch.setattr(chat_v2_routes, "get_step_run", get_step)
    monkeypatch.setattr(chat_v2_routes, "get_task", get_task)


async def _return_context_scope(_request: Any, context: dict[str, Any]) -> Any:
    return context["scope"]


def _cursor(scope_key: str) -> str:
    return encode_cursor(
        InternalChatCursorPayload(
            scope_key=scope_key,
            conversation_id=None,
            projection_version=PROJECTION_VERSION,
            session_watermarks=[
                CursorSessionWatermark(store="intaris", session_id="session-1", last_seq=0)
            ],
            lineage=[
                CursorLineageEntry(
                    store="intaris", session_id="session-1", role="session", ordinal=0
                )
            ],
            view_revision=0,
            issued_at="2026-01-01T00:00:00Z",
        ),
        "route-test-secret",
    )


class _SessionContext:
    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None


def _tx(
    client_txn_id: str,
    *,
    operation: str = "send_message",
    payload_hash: str = "hash",
    status: str = "accepted",
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        transaction_id=f"chat_txn_{client_txn_id}",
        conversation_id="conv-1",
        principal_id="user@test.com",
        client_txn_id=client_txn_id,
        operation=operation,
        payload_hash=payload_hash,
        status=status,
        result=result,
        error=error,
    )


class _Scheduler:
    def __init__(
        self,
        *,
        cancelled: bool = False,
        queued: list[dict[str, Any]] | None = None,
        error: TurnError | None = None,
        update_result: dict[str, Any] | None | bool = True,
        durable_queued: bool | None = None,
    ) -> None:
        self.cancelled = cancelled
        self.queued = queued or []
        self.error = error
        self.update_result = update_result
        self.durable_queued = durable_queued
        self.submitted: list[dict[str, Any]] = []
        self.cancel_calls: list[tuple[str, bool]] = []
        self.deleted: list[tuple[str, str]] = []
        self.updated: list[tuple[str, str, str]] = []

    async def submit_turn(
        self,
        conversation_id: str,
        content: str,
        **kwargs: Any,
    ) -> TurnError | None:
        self.submitted.append(
            {
                "conversation_id": conversation_id,
                "content": content,
                "client_message_id": kwargs.get("client_message_id"),
                "chat_mode": kwargs.get("one_shot_chat_mode"),
                "idempotency_scope": kwargs.get("idempotency_scope"),
                "idempotency_key": kwargs.get("idempotency_key"),
            }
        )
        durable_observer = kwargs.get("durable_admission_observer")
        if callable(durable_observer) and self.durable_queued is not None:
            await durable_observer(
                SimpleNamespace(
                    request=SimpleNamespace(
                        request_id="dtr-1",
                        turn_id="turn-1",
                    ),
                    created=True,
                    queued_behind_predecessor=self.durable_queued,
                )
            )
        return self.error

    async def cancel_turn(self, conversation_id: str, *, clear_queue: bool) -> bool:
        self.cancel_calls.append((conversation_id, clear_queue))
        return self.cancelled

    async def durable_running_turn_state(self, _conversation_id: str) -> dict[str, Any] | None:
        if not self.cancelled:
            return None
        return {
            "turn_id": "turn-1",
            "session_id": "session-1",
            "status": "cancelling",
        }

    def active_turn_checkpoint(self, _conversation_id: str) -> None:
        return None

    async def cancel_queued_message(self, conversation_id: str, queue_id: str) -> bool:
        self.deleted.append((conversation_id, queue_id))
        return True

    async def update_queued_message(
        self,
        conversation_id: str,
        queue_id: str,
        *,
        content: str,
    ) -> dict[str, Any] | None:
        self.updated.append((conversation_id, queue_id, content))
        if self.update_result is None:
            return None
        for item in self.queued:
            if item.get("queue_id") == queue_id:
                item["content"] = content
                return item
        return {"queue_id": queue_id, "content": content}

    def queued_messages(self, _conversation_id: str) -> list[Any]:
        return self.queued

    async def get_queued_messages(self, _conversation_id: str) -> list[Any]:
        return self.queued
