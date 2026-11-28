from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cognis.core.immutable_prefix import ImmutablePrefixEntry
from cognis.core.project_context import (
    ProjectContextEntry,
    ProjectMetadataEntry,
    normalize_project_path,
    project_context_event_data,
)
from cognis.core.prompt_cache_state import prompt_cache_observation
from cognis.core.redis_service import RedisService
from cognis.core.session_cache import (
    CachedEvent,
    CanonicalHistoryUnavailable,
    SessionCache,
    _deserialize_entry,
    _serialize_entry,
    drop_prompt_token_calibration_if_oversized,
)
from cognis.models.session import (
    EventAppendResult,
    EventPaginationError,
    EventReadResult,
    SessionEvent,
    SessionModel,
)


def test_legacy_cached_event_projections_require_canonical_reload() -> None:
    from cognis.core.session_cache import CachedSessionState

    entry = CachedSessionState(session_id="rotated-session", intaris_session_id="rotated-session")
    entry.initialized = True
    entry.projection_decisions = {
        "event:9": [
            {
                "operation": "omit_event",
                "rendering_policy_version": 1,
                "parameters": {"event_seq": 9},
            }
        ]
    }
    encoded = _serialize_entry(entry)
    assert _deserialize_entry(encoded).canonical_stale is False
    legacy = json.loads(encoded)
    legacy.pop("projection_scope_version")
    assert _deserialize_entry(json.dumps(legacy)).canonical_stale is True
    legacy["projection_decisions"] = {}
    assert _deserialize_entry(json.dumps(legacy)).canonical_stale is False


@pytest.mark.asyncio
async def test_projection_decisions_rebuild_from_lifecycle_events_and_survive_cache_encoding() -> (
    None
):
    cache = SessionCache(_Guardrails())
    session = _session()
    await cache.refresh(session)
    entry = cache.get_entry(session.session_id)
    assert entry is not None

    cache._apply_cached_event(
        entry,
        CachedEvent(
            seq=4,
            type="lifecycle",
            data={
                "event": "context_projection",
                "decisions": [
                    {
                        "call_id": "call-1",
                        "operation": "compact_result",
                        "rendering_policy_version": 1,
                        "parameters": {},
                    },
                    {
                        "event_seq": 23,
                        "operation": "omit_event",
                        "rendering_policy_version": 1,
                        "parameters": {},
                    },
                    {
                        "call_id": "call-invalid-operation",
                        "operation": [],
                        "rendering_policy_version": 1,
                        "parameters": {},
                    },
                    {
                        "call_id": "call-missing-parameter",
                        "operation": "clear_arguments",
                        "rendering_policy_version": 1,
                        "parameters": {},
                    },
                ],
            },
        ),
    )

    assert cache.get_projection_decisions(session.session_id) == {
        "call-1": [
            {
                "operation": "compact_result",
                "rendering_policy_version": 1,
                "parameters": {},
            }
        ],
        "event:23": [
            {
                "operation": "omit_event",
                "rendering_policy_version": 1,
                "parameters": {"event_seq": 23},
            }
        ],
    }
    assert (
        _deserialize_entry(_serialize_entry(entry)).projection_decisions
        == entry.projection_decisions
    )
    assert "call-invalid-operation" not in entry.projection_decisions
    assert "call-missing-parameter" not in entry.projection_decisions


@pytest.mark.asyncio
async def test_cold_cache_rebuilds_projection_decisions_from_intaris_events() -> None:
    class Guardrails(_Guardrails):
        async def read_events(self, *args: object, **kwargs: object) -> EventReadResult:
            del args, kwargs
            return EventReadResult(
                events=[
                    {
                        "seq": 9,
                        "type": "lifecycle",
                        "data": {
                            "event": "context_projection",
                            "decisions": [
                                {
                                    "call_id": "call-cold",
                                    "operation": "compact_result",
                                    "rendering_policy_version": 1,
                                    "parameters": {},
                                }
                            ],
                        },
                    }
                ],
                last_seq=9,
                has_more=False,
            )

    cache = SessionCache(Guardrails())
    session = _session("session-cold-projection")

    await cache.refresh(session)
    assert cache.get_projection_decisions(session.session_id) == {
        "call-cold": [
            {
                "operation": "compact_result",
                "rendering_policy_version": 1,
                "parameters": {},
            }
        ]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("evict", [False, True])
async def test_context_acquisition_recovers_invalidation_after_refresh(
    evict: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    guardrails = _Guardrails()
    cache = SessionCache(guardrails)
    session = _session()
    await cache.refresh(session)
    expected = cache.get_context_snapshot(session.session_id)
    if evict:
        await cache.evict_local(session.session_id)
    else:
        await cache.invalidate_canonical(session.session_id)

    async def invalidate_during_redis_write(*args: object, **kwargs: object) -> None:
        await cache.invalidate_canonical(session.session_id)

    # Invalidation can run even before refresh returns: Redis is awaited
    # outside the canonical lock. Acquisition must already own its snapshot.
    monkeypatch.setattr(cache, "_redis_set", invalidate_during_redis_write)
    snapshot = await cache.acquire_context_snapshot(session)
    assert snapshot.events == expected.events
    assert snapshot.prefix_entries == expected.prefix_entries
    assert snapshot.last_event_seq == expected.last_event_seq
    assert snapshot.last_compaction_summary == expected.last_compaction_summary
    assert cache.get_entry(session.session_id).canonical_stale
    assert guardrails.calls == [0, 0]


@pytest.mark.asyncio
async def test_context_acquisition_revalidates_redis_hydration_after_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guardrails = _Guardrails()
    cache = SessionCache(guardrails)
    session = _session()
    entry = await cache.refresh(session)
    expected = cache.get_context_snapshot(session.session_id)
    # Simulate an older Redis generation returned when L1 was evicted.
    next_seq = entry.last_event_seq + 1
    monkeypatch.setattr(
        guardrails,
        "read_events",
        AsyncMock(
            return_value=EventReadResult(
                events=[
                    {"seq": next_seq, "type": "user_message", "data": {"content": "new admission"}}
                ],
                last_seq=next_seq,
                has_more=False,
            )
        ),
    )
    await cache.evict_local(session.session_id)
    monkeypatch.setattr(cache, "_redis_get", AsyncMock(return_value=entry))
    snapshot = await cache.acquire_context_snapshot(session)
    assert snapshot.events[: len(expected.events)] == expected.events
    assert snapshot.last_event_seq == next_seq
    assert snapshot.events[-1].data["content"] == "new admission"
    guardrails.read_events.assert_awaited_once()


@pytest.mark.asyncio
async def test_context_acquisition_warm_path_does_not_read_intaris() -> None:
    guardrails = _Guardrails()
    cache = SessionCache(guardrails)
    session = _session()
    await cache.refresh(session)
    expected = cache.get_context_snapshot(session.session_id)
    assert await cache.acquire_context_snapshot(session) == expected
    assert guardrails.calls == [0]


@pytest.mark.asyncio
async def test_context_acquisition_failed_reload_remains_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guardrails = _Guardrails()
    cache = SessionCache(guardrails)
    session = _session()
    await cache.refresh(session)
    await cache.invalidate_canonical(session.session_id)
    monkeypatch.setattr(
        guardrails, "read_events", AsyncMock(side_effect=RuntimeError("Intaris unavailable"))
    )
    with pytest.raises(RuntimeError, match="Intaris unavailable"):
        await cache.acquire_context_snapshot(session)
    assert cache.get_entry(session.session_id).canonical_stale


@pytest.mark.asyncio
async def test_session_cache_closes_only_owned_redis_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injected = RedisService("")
    injected_close = AsyncMock()
    monkeypatch.setattr(injected, "aclose", injected_close)
    injected_cache = SessionCache(_Guardrails(), redis_service=injected)

    await injected_cache.aclose()

    injected_close.assert_not_awaited()

    owned_close = AsyncMock()
    monkeypatch.setattr("cognis.core.session_cache.RedisService.aclose", owned_close)
    owned_cache = SessionCache(_Guardrails(), redis_url="redis://localhost")

    await owned_cache.aclose()

    owned_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_session_cache_uses_byte_payloads_with_injected_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RedisService("")
    redis_set = AsyncMock(return_value=True)
    redis_eval = AsyncMock(return_value=1)
    monkeypatch.setattr(service, "set", redis_set)
    monkeypatch.setattr(service, "eval", redis_eval)
    cache = SessionCache(_Guardrails(), redis_service=service, redis_ttl_seconds=45)

    await cache.refresh(_session("session-bytes"))

    key, payload = redis_set.await_args.args
    assert key.startswith("cognis:session-cache:v5:session-bytes:")
    assert ":chunk:" in key
    assert isinstance(payload, bytes)
    assert redis_set.await_args.kwargs == {"ttl_seconds": 45}
    metadata = redis_eval.await_args.kwargs["args"][3]
    assert isinstance(metadata, bytes)
    assert b'"events":[]' in metadata


@pytest.mark.asyncio
async def test_session_cache_classifies_redis_read_failure_as_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RedisService("")
    service.configured = True
    redis_get = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "get", redis_get)
    error_inc = Mock()
    miss_inc = Mock()
    monkeypatch.setattr(
        "cognis.core.session_cache.REDIS_ERRORS",
        SimpleNamespace(inc=error_inc),
    )
    monkeypatch.setattr(
        "cognis.core.session_cache.REDIS_MISSES",
        SimpleNamespace(inc=miss_inc),
    )
    cache = SessionCache(_Guardrails(), redis_service=service)

    assert await cache._redis_get("session-failed") is None  # noqa: SLF001

    error_inc.assert_called_once_with()
    miss_inc.assert_not_called()
    assert [call.args[0] for call in redis_get.await_args_list] == [
        "cognis:session-cache:v5:session-failed",
        "cognis:session-cache:v2:session-failed",
    ]


@pytest.mark.asyncio
async def test_session_cache_append_writes_only_the_new_event_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RedisService("")
    redis_set = AsyncMock(return_value=True)
    redis_eval = AsyncMock(return_value=1)
    monkeypatch.setattr(service, "set", redis_set)
    monkeypatch.setattr(service, "eval", redis_eval)
    cache = SessionCache(_Guardrails(), redis_service=service)
    session = _session("session-incremental")
    await cache.refresh(session)
    redis_set.reset_mock()
    redis_eval.reset_mock()

    await cache.append_recorded_events(
        session,
        [SessionEvent(type="assistant_message", data={"content": "new"})],
        EventAppendResult(ok=True, count=1, first_seq=13, last_seq=13),
    )

    redis_set.assert_awaited_once()
    chunk = json.loads(redis_set.await_args.args[1].decode("utf-8"))
    assert [event["seq"] for event in chunk["events"]] == [13]
    metadata = redis_eval.await_args.kwargs["args"][3]
    assert isinstance(metadata, bytes)
    assert b'"events":[]' in metadata
    assert b'"last_event_seq":13' in metadata


@pytest.mark.asyncio
async def test_cold_redis_hydration_does_not_block_warm_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RedisService("")
    release = asyncio.Event()

    async def slow_get(key: str) -> bytes | None:
        if "session-cold" in key:
            await release.wait()
        return None

    monkeypatch.setattr(service, "get", slow_get)
    cache = SessionCache(_Guardrails(), redis_service=service)
    warm_session = _session("session-warm")
    cache._entries[warm_session.session_id] = await SessionCache(  # noqa: SLF001
        _Guardrails()
    ).refresh(warm_session)

    cold_task = asyncio.create_task(cache._ensure_entry(_session("session-cold")))  # noqa: SLF001
    await asyncio.sleep(0)
    warm_entry = await asyncio.wait_for(cache._ensure_entry(warm_session), timeout=0.1)  # noqa: SLF001

    assert warm_entry.session_id == warm_session.session_id
    release.set()
    await cold_task
    await cache.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["none", "compaction", "skill", "depth"])
async def test_incremental_redis_generation_hydrates_complete_cached_event_chain(
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    values: dict[str, bytes] = {}
    service = RedisService("")

    async def fake_get(key: str) -> bytes | None:
        return values.get(key)

    async def fake_set(key: str, value: bytes, *, ttl_seconds: int) -> bool:
        del ttl_seconds
        values[key] = value
        return True

    async def fake_eval(
        script: str,
        *,
        keys: tuple[str, ...],
        args: tuple[object, ...],
    ) -> int:
        del script
        candidate = args[3]
        assert isinstance(candidate, bytes)
        current = values.get(keys[0])
        if current is not None:
            current_metadata = json.loads(current)
            if current_metadata["generation"] != args[0]:
                return 0
            if int(current_metadata["last_event_seq"]) > int(args[1]):
                return 0
            if str(current_metadata.get("event_head") or "") != args[2]:
                return 0
        elif args[0]:
            return 0
        values[keys[0]] = candidate
        return 1

    monkeypatch.setattr(service, "get", fake_get)
    monkeypatch.setattr(service, "set", fake_set)
    monkeypatch.setattr(service, "eval", fake_eval)
    session = _session("session-chain")
    writer = SessionCache(_Guardrails(), redis_service=service)
    await writer.refresh(session)
    await writer.append_recorded_events(
        session,
        [SessionEvent(type="assistant_message", data={"content": "new"})],
        EventAppendResult(ok=True, count=1, first_seq=13, last_seq=13),
    )

    reader = SessionCache(_Guardrails(), redis_service=service)
    # Hydration must decode each wire value only once, without re-encoding the
    # full transcript (which previously multiplied peak memory).
    with monkeypatch.context() as hydration_patch:
        hydration_patch.setattr(
            "cognis.core.session_cache.json.dumps",
            Mock(side_effect=AssertionError("hydration must not serialize history")),
        )
        hydrated = await reader._ensure_entry(session)  # noqa: SLF001

    assert [event.seq for event in hydrated.events] == [4, 13]
    assert hydrated.last_event_seq == 13
    assert hydrated.redis_persisted_seq == 13
    assert hydrated.redis_event_head
    old_generation = hydrated.redis_generation
    if replacement == "compaction":
        await writer.apply_compaction(session, summary="retained summary", compaction_seq=12)
    elif replacement == "skill":
        for seq in (14, 15):
            await writer.append_recorded_events(
                session,
                [
                    SessionEvent(
                        type="developer_message",
                        data={
                            "kind": "loaded_skill",
                            "skill_id": "skill_daily",
                            "content": f"revision {seq}",
                            "context_injection": True,
                            "replayable": True,
                            "visibility": "agent_context",
                        },
                    )
                ],
                EventAppendResult(ok=True, count=1, first_seq=seq, last_seq=seq),
            )
    elif replacement == "depth":
        for seq in range(14, 80):
            await writer.append_recorded_events(
                session,
                [SessionEvent(type="assistant_message", data={"content": str(seq)})],
                EventAppendResult(ok=True, count=1, first_seq=seq, last_seq=seq),
            )
    if replacement != "none":
        fresh = SessionCache(_Guardrails(), redis_service=service)
        current = await fresh._ensure_entry(session)  # noqa: SLF001
        assert current.redis_generation != old_generation
        assert current.redis_chain_depth <= 32
        expected = writer.get_entry(session.session_id)
        assert expected is not None
        assert [(event.seq, event.data) for event in current.events] == [
            (event.seq, event.data) for event in expected.events
        ]
        # The old worker cannot republish removed membership, even at a higher watermark.
        canonical_metadata = values[f"cognis:session-cache:v5:{session.session_id}"]
        await reader.append_recorded_events(
            session,
            [SessionEvent(type="assistant_message", data={"content": "stale"})],
            EventAppendResult(ok=True, count=1, first_seq=14, last_seq=14),
        )
        assert values[f"cognis:session-cache:v5:{session.session_id}"] == canonical_metadata
        await fresh.aclose()
    await writer.aclose()
    await reader.aclose()


@pytest.mark.asyncio
async def test_local_eviction_waits_for_locked_entry_without_touching_redis() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session("session-locked")
    entry = await cache.refresh(session)
    redis_delete = AsyncMock()
    cache._redis_delete = redis_delete  # type: ignore[method-assign]  # noqa: SLF001

    await entry.lock.acquire()
    try:
        assert not await cache.evict_local(session.session_id)
        assert cache.get_entry(session.session_id) is entry
        eviction_task = cache._local_eviction_tasks[session.session_id]  # noqa: SLF001
    finally:
        entry.lock.release()

    await asyncio.wait_for(eviction_task, timeout=1)
    assert cache.get_entry(session.session_id) is None
    redis_delete.assert_not_awaited()
    await cache.aclose()


@pytest.mark.asyncio
async def test_canonical_invalidation_preserves_ephemeral_session_overrides() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session("session-overrides")
    entry = await cache.refresh(session)
    entry.model_override = "openai/test-model"
    entry.model_override_provider_id = "provider-1"
    entry.reasoning_effort_override = "high"
    entry.loaded_skill_ids = {"skill-1"}
    entry.activated_skill_ids = {"skill-1"}
    entry.last_tool_runtime_info = {"executor_id": "executor-1"}
    entry.discovered_tool_handles = {"tool-1": object()}  # type: ignore[dict-item]
    project_metadata = ProjectMetadataEntry(
        project_id="project-1",
        project_name="Project One",
        content="Metadata",
        content_hash="metadata-hash",
        seq=12,
    )
    project_context = ProjectContextEntry(
        project_root="/workspace/project-1",
        source_path="/workspace/project-1/AGENTS.md",
        content="Instructions",
        content_hash="instructions-hash",
        seq=13,
    )
    entry.project_metadata_contexts = {"project-1": project_metadata}
    entry.project_contexts = {project_context.project_root: project_context}

    assert await cache.invalidate_canonical(session.session_id)
    assert entry.canonical_stale
    assert entry.events == []
    assert entry.last_event_seq == 0
    assert entry.discovered_tool_handles == {}
    assert entry.project_metadata_contexts == {"project-1": project_metadata}
    assert entry.project_contexts == {project_context.project_root: project_context}
    refreshed = await cache.refresh(session)

    assert refreshed is entry
    assert not refreshed.canonical_stale
    assert refreshed.model_override == "openai/test-model"
    assert refreshed.model_override_provider_id == "provider-1"
    assert refreshed.reasoning_effort_override == "high"
    assert refreshed.loaded_skill_ids == {"skill-1"}
    assert refreshed.activated_skill_ids == {"skill-1"}
    assert refreshed.last_tool_runtime_info == {"executor_id": "executor-1"}
    assert refreshed.project_metadata_contexts == {"project-1": project_metadata}
    assert refreshed.project_contexts == {project_context.project_root: project_context}
    await cache.aclose()


class _Guardrails:
    def __init__(self) -> None:
        self.calls: list[int] = []

    async def read_events(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int = 0,
        types: list[str] | None = None,
        last_n: int | None = None,
        allow_missing_stream: bool = False,
    ) -> object:
        del session_id, allow_missing_stream, limit, types, last_n
        self.calls.append(after_seq)
        if after_seq == 0:
            return type(
                "EventRead",
                (),
                {
                    "events": [
                        {"seq": 1, "type": "user_message", "data": {"content": "old"}},
                        {
                            "seq": 2,
                            "type": "assistant_message",
                            "data": {
                                "content": "older",
                                "responses_output_items": [
                                    {
                                        "type": "reasoning",
                                        "id": "rs_cached",
                                        "encrypted_content": "opaque",
                                    }
                                ],
                            },
                        },
                        {
                            "seq": 3,
                            "type": "compaction_summary",
                            "data": {"summary": "compact"},
                        },
                        {
                            "seq": 4,
                            "type": "assistant_message",
                            "data": {
                                "content": "recent",
                                "responses_output_items": [
                                    {
                                        "type": "reasoning",
                                        "id": "rs_tail",
                                        "encrypted_content": "opaque-tail",
                                    }
                                ],
                            },
                        },
                        {
                            "seq": 10,
                            "type": "developer_message",
                            "data": {
                                "role": "developer",
                                "source": "memory_instructions",
                                "content": "Use memory carefully.",
                            },
                        },
                        {
                            "seq": 11,
                            "type": "developer_message",
                            "data": {
                                "role": "developer",
                                "source": "core_memories",
                                "content": "Prefers Python.",
                            },
                        },
                        {
                            "seq": 12,
                            "type": "context_snapshot",
                            "data": {
                                "source": "bootstrap",
                                "extras": {
                                    "memory_policy_fingerprint": "policy-v1",
                                    "memory_mode": "full_auto",
                                },
                                "entries": [
                                    {
                                        "role": "developer",
                                        "source": "memory_instructions",
                                        "seq": 10,
                                    },
                                    {
                                        "role": "developer",
                                        "source": "core_memories",
                                        "seq": 11,
                                    },
                                ],
                            },
                        },
                    ],
                    "last_seq": 12,
                    "has_more": False,
                },
            )()
        return type(
            "EventRead",
            (),
            {
                "events": [{"seq": 5, "type": "assistant_message", "data": {"content": "latest"}}],
                "last_seq": 5,
                "has_more": False,
            },
        )()


class _RestartGuardrails:
    def __init__(self) -> None:
        self.calls: list[int] = []

    async def read_events(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int = 0,
        types: list[str] | None = None,
        last_n: int | None = None,
        allow_missing_stream: bool = False,
    ) -> object:
        del session_id, allow_missing_stream, limit, types, last_n
        self.calls.append(after_seq)
        if after_seq == 0:
            return type(
                "EventRead",
                (),
                {
                    "events": [
                        {
                            "seq": 1,
                            "type": "developer_message",
                            "data": {
                                "role": "developer",
                                "source": "core_memories",
                                "content": "Existing identity.",
                            },
                        },
                        {
                            "seq": 2,
                            "type": "context_snapshot",
                            "data": {
                                "source": "bootstrap",
                                "entries": [
                                    {
                                        "role": "developer",
                                        "source": "core_memories",
                                        "seq": 1,
                                    }
                                ],
                            },
                        },
                        {"seq": 3, "type": "user_message", "data": {"content": "before"}},
                        {
                            "seq": 4,
                            "type": "assistant_message",
                            "data": {"content": "previous reply"},
                        },
                        {
                            "seq": 5,
                            "type": "user_message",
                            "data": {"content": "continued after restart"},
                        },
                    ],
                    "last_seq": 5,
                    "has_more": False,
                },
            )()
        return type(
            "EventRead",
            (),
            {"events": [], "last_seq": after_seq, "has_more": False},
        )()


def _session(session_id: str = "session-1") -> SessionModel:
    return SessionModel(
        session_id=session_id,
        conversation_id="conv-1",
        user_email="user@example.com",
        agent_id="agent-1",
        intaris_session_id=session_id,
    )


@pytest.mark.asyncio
async def test_session_cache_cold_and_warm_paths() -> None:
    guardrails = _Guardrails()
    cache = SessionCache(guardrails, max_entries=10)

    entry = await cache.refresh(_session())

    assert guardrails.calls == [0]
    assert entry.last_compaction_seq == 3
    assert entry.last_compaction_summary == "compact"
    assert [event.seq for event in entry.events] == [4]
    assert entry.events[0].data["responses_output_items"][0]["encrypted_content"] == "opaque-tail"
    assert [item.source for item in cache.get_prefix_entries("session-1")] == [
        "memory_instructions",
        "core_memories",
    ]
    assert entry.memory_policy_fingerprint == "policy-v1"
    assert entry.memory_policy_mode == "full_auto"

    warm_entry = await cache.refresh(_session())

    assert warm_entry is entry
    assert guardrails.calls == [0, 12]
    assert [event.seq for event in warm_entry.events] == [4, 5]


@pytest.mark.asyncio
async def test_session_cache_warm_refresh_rebuilds_prefix_when_initialized_entry_is_missing_it() -> (
    None
):
    guardrails = _Guardrails()
    cache = SessionCache(guardrails, max_entries=10)
    session = _session()

    entry = await cache.refresh(session)
    guardrails.calls.clear()

    entry.prefix_entries = []
    entry.context_snapshot_seq = 0
    entry.context_snapshot_source = None

    warm_entry = await cache.refresh(session)

    assert warm_entry is entry
    assert guardrails.calls == [12, 0]
    assert [item.source for item in cache.get_prefix_entries(session.session_id)] == [
        "memory_instructions",
        "core_memories",
    ]


@pytest.mark.asyncio
async def test_session_cache_hydrates_full_history_after_restart_append() -> None:
    guardrails = _RestartGuardrails()
    cache = SessionCache(guardrails, max_entries=10)
    session = _session()

    entry = await cache.append_recorded_events(
        session,
        [SessionEvent(type="user_message", data={"content": "continued after restart"})],
        EventAppendResult(ok=True, count=1, first_seq=5, last_seq=5),
    )

    assert entry.initialized is False
    assert [event.seq for event in cache.get_events_since_compaction(session.session_id)] == [5]

    refreshed = await cache.refresh(session)

    assert refreshed.initialized is True
    assert guardrails.calls == [0]
    assert [event.seq for event in cache.get_events_since_compaction(session.session_id)] == [
        3,
        4,
        5,
    ]
    assert [
        event.data["content"] for event in cache.get_events_since_compaction(session.session_id)
    ] == [
        "before",
        "previous reply",
        "continued after restart",
    ]
    assert [item.source for item in cache.get_prefix_entries(session.session_id)] == [
        "core_memories"
    ]


@pytest.mark.asyncio
async def test_session_cache_appends_recorded_events_and_applies_compaction() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    append_result = EventAppendResult(ok=True, count=1, first_seq=6, last_seq=6)
    await cache.append_recorded_events(
        session,
        [SessionEvent(type="assistant_message", data={"content": "new"})],
        append_result,
    )
    assert [event.seq for event in cache.get_events_since_compaction(session.session_id)] == [4, 6]

    await cache.apply_compaction(session, summary="fresh summary", compaction_seq=6)
    assert cache.get_compaction_summary(session.session_id) == "fresh summary"
    assert cache.get_events_since_compaction(session.session_id) == []


@pytest.mark.asyncio
async def test_get_events_since_compaction_returns_memoized_reference_until_append() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    first = cache.get_events_since_compaction(session.session_id)
    second = cache.get_events_since_compaction(session.session_id)
    filtered_first = cache.get_events_since_compaction(
        session.session_id,
        ["user_message", "assistant_message"],
    )
    filtered_second = cache.get_events_since_compaction(
        session.session_id,
        ["user_message", "assistant_message"],
    )

    assert second is first
    assert filtered_second is filtered_first
    assert filtered_first is not first

    await cache.append_recorded_events(
        session,
        [SessionEvent(type="assistant_message", data={"content": "new"})],
        EventAppendResult(ok=True, count=1, first_seq=13, last_seq=13),
    )

    after_append = cache.get_events_since_compaction(session.session_id)
    assert after_append is not first
    assert [event.seq for event in after_append][-1] == 13


class _GapGuardrails:
    """Simulates a direct write (seq 6) recorded by another writer.

    Cold load returns seqs 1-4 (last_seq 4). The warm refresh after the
    gap-deferred append returns the externally written seq 6 plus the
    already-cached seqs 7-8.
    """

    def __init__(self) -> None:
        self.calls: list[int] = []

    async def read_events(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int = 0,
        types: list[str] | None = None,
        last_n: int | None = None,
        allow_missing_stream: bool = False,
    ) -> object:
        del session_id, allow_missing_stream, limit, types, last_n
        self.calls.append(after_seq)
        if after_seq == 0:
            return type(
                "EventRead",
                (),
                {
                    "events": [
                        {
                            "seq": 1,
                            "type": "developer_message",
                            "data": {
                                "role": "developer",
                                "source": "core_memories",
                                "content": "Identity.",
                            },
                        },
                        {
                            "seq": 2,
                            "type": "context_snapshot",
                            "data": {
                                "source": "bootstrap",
                                "entries": [
                                    {
                                        "role": "developer",
                                        "source": "core_memories",
                                        "seq": 1,
                                    }
                                ],
                            },
                        },
                        {"seq": 3, "type": "user_message", "data": {"content": "delegate this"}},
                        {"seq": 4, "type": "tool_call", "data": {"name": "delegate"}},
                    ],
                    "last_seq": 4,
                    "has_more": False,
                },
            )()
        return type(
            "EventRead",
            (),
            {
                "events": [
                    {
                        "seq": 6,
                        "type": "delegation",
                        "data": {"status": "completed", "child_session_id": "child-1"},
                    },
                    {"seq": 7, "type": "tool_result", "data": {"name": "delegate"}},
                    {"seq": 8, "type": "assistant_message", "data": {"content": "done"}},
                ],
                "last_seq": 8,
                "has_more": False,
            },
        )()


@pytest.mark.asyncio
async def test_session_cache_gap_append_backfills_missing_seqs_before_publish() -> None:
    """A seq gap on append must repair the cache before another replica reads it.

    Scenario: a delegation-completed event is written directly to Intaris
    (seq 6, bypassing the cache) while the parent turn's next flush lands at
    seqs 7-8. Advancing the watermark to 8 would make a warm refresh
    (after_seq=8) skip seq 6 forever. Deferring repair until a later request
    exposes a partial timeline to another controller replica.
    """
    guardrails = _GapGuardrails()
    cache = SessionCache(guardrails, max_entries=10)
    session = _session()
    await cache.refresh(session)  # cold load, watermark=4

    # Parent flush lands at seqs 7-8 — seq 6 was written by another writer.
    entry = await cache.append_recorded_events(
        session,
        [
            SessionEvent(type="tool_result", data={"name": "delegate"}),
            SessionEvent(type="assistant_message", data={"content": "done"}),
        ],
        EventAppendResult(ok=True, count=2, first_seq=7, last_seq=8),
    )

    # The immediate repair reads after the contiguous watermark (4), not 8.
    assert guardrails.calls == [0, 4]
    seqs = [event.seq for event in cache.get_events_since_compaction(session.session_id)]
    assert seqs == [3, 4, 6, 7, 8]
    assert entry.last_event_seq == 8
    # No duplicates from the re-fetched seqs 7-8.
    assert len(seqs) == len(set(seqs))


@pytest.mark.asyncio
async def test_session_cache_failed_gap_backfill_marks_canonical_state_stale() -> None:
    guardrails = _GapGuardrails()
    cache = SessionCache(guardrails, max_entries=10)
    session = _session()
    await cache.refresh(session)

    async def failed_refresh(_session):
        raise RuntimeError("Intaris unavailable")

    cache.refresh = failed_refresh
    entry = await cache.append_recorded_events(
        session,
        [SessionEvent(type="assistant_message", data={"content": "later"})],
        EventAppendResult(ok=True, count=1, first_seq=7, last_seq=7),
    )

    assert entry.canonical_stale is True


@pytest.mark.asyncio
async def test_session_cache_skips_duplicate_seqs_on_idempotent_replay() -> None:
    """Re-appending a batch whose seqs are already cached must be a no-op.

    Intaris idempotency-key dedup returns the FIRST batch's seqs when a
    byte-identical batch is replayed; re-appending would duplicate the
    events out of position at the end of the cached list.
    """
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    events = [SessionEvent(type="assistant_message", data={"content": "notice"})]
    result = EventAppendResult(ok=True, count=1, first_seq=6, last_seq=6)
    await cache.append_recorded_events(session, events, result)
    await cache.append_recorded_events(session, events, result)

    seqs = [event.seq for event in cache.get_events_since_compaction(session.session_id)]
    assert seqs.count(6) == 1


@pytest.mark.asyncio
async def test_session_cache_orders_out_of_order_appends_by_seq() -> None:
    """Cache appends landing out of seq order must be consumed in seq order."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    entry = await cache.append_recorded_events(
        session,
        [SessionEvent(type="assistant_message", data={"content": "later"})],
        EventAppendResult(ok=True, count=1, first_seq=8, last_seq=8),
    )
    entry = await cache.append_recorded_events(
        session,
        [SessionEvent(type="delegation", data={"status": "completed"})],
        EventAppendResult(ok=True, count=1, first_seq=6, last_seq=6),
    )

    seqs = [event.seq for event in entry.events]
    assert seqs == sorted(seqs)


@pytest.mark.asyncio
async def test_session_cache_keeps_replayable_developer_context_in_history() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session("session-memory")

    await cache.append_recorded_events(
        session,
        [
            SessionEvent(
                type="developer_message",
                data={
                    "role": "developer",
                    "source": "memory_search",
                    "content": '<memory_context trust="untrusted">\n'
                    "Recalled memories:\n- Uses pytest\n</memory_context>",
                    "context_injection": True,
                    "replayable": True,
                    "replay_scope": "same_session",
                    "visibility": "agent_context",
                    "model_role": "system",
                },
            )
        ],
        EventAppendResult(ok=True, count=1, first_seq=1, last_seq=1),
    )

    events = cache.get_events_since_compaction(session.session_id)
    assert [event.type for event in events] == ["developer_message"]
    assert events[0].data["source"] == "memory_search"
    assert cache.get_prefix_entries(session.session_id) == []


@pytest.mark.asyncio
async def test_legacy_daily_brief_loaded_skill_event_preserves_v12_contract() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session("session-daily-v12")

    await cache.append_recorded_events(
        session,
        [
            SessionEvent(
                type="developer_message",
                data={
                    "kind": "loaded_skill",
                    "skill_id": "skill_daily",
                    "skill_name": "daily-brief",
                    "content_hash": "hash-v12",
                    "content": "<loaded_skill>Use daily_brief_v12.</loaded_skill>",
                },
            )
        ],
        EventAppendResult(ok=True, count=1, first_seq=1, last_seq=1),
    )

    snapshot = cache.get_loaded_skill_snapshots(session.session_id)["skill_daily"]
    assert snapshot["contract_version"] == 12
    assert snapshot["content_hash"] == "hash-v12"


@pytest.mark.asyncio
async def test_loaded_skill_credential_description_is_redacted_in_live_and_replayed_snapshot() -> (
    None
):
    secret = "AbCd9" * 8
    description = "x " * 100 + "AWS_SECRET_ACCESS_KEY=" + secret
    cache = SessionCache(_Guardrails())
    session = _session("loaded-credential-session")
    await cache.refresh(session)
    cache.store_loaded_skill_snapshot(session.session_id, "loaded", {"description": description})
    assert (
        secret[:8]
        not in cache.get_loaded_skill_snapshots(session.session_id)["loaded"]["description"]
    )
    await cache.append_recorded_events(
        session,
        [
            SessionEvent(
                type="lifecycle",
                data={
                    "event": "loaded_skill_snapshot",
                    "skill_id": "loaded",
                    "description": description,
                    "name": "Runbook",
                },
            )
        ],
        EventAppendResult(ok=True, count=1, first_seq=1, last_seq=1),
    )
    assert (
        secret[:8]
        not in cache.get_loaded_skill_snapshots(session.session_id)["loaded"]["description"]
    )
    await cache.aclose()


@pytest.mark.asyncio
async def test_loaded_skill_summary_survives_record_reload_and_cold_rotation() -> None:
    from cognis.core.guardrails_context import loaded_skills_context

    events = [
        {
            "seq": version,
            "type": "lifecycle",
            "data": {
                "event": "loaded_skill_snapshot",
                "skill_id": "loaded",
                "name": "Runbook",
                "description": description,
                "version_number": version,
                "version_id": f"version-{version}",
                "content_hash": f"hash-{version}",
            },
        }
        for version, description in ((1, "Original summary"), (2, "Reloaded summary"))
    ]
    guardrails = _Guardrails()
    session = _session("loaded-session")
    cache = SessionCache(guardrails)
    for row in events:
        await cache.append_recorded_events(
            session,
            [SessionEvent(type=row["type"], data=row["data"])],
            EventAppendResult(ok=True, count=1, first_seq=row["seq"], last_seq=row["seq"]),
        )
        skill = loaded_skills_context(cache.get_loaded_skill_snapshots(session.session_id))[
            "skills"
        ][0]
        assert skill["summary"] == row["data"]["description"]
        assert skill["summary_missing"] is False
    await cache.evict_local(session.session_id)

    async def replay(session_id, **kwargs):
        rows = events if session_id == session.session_id else []
        return SimpleNamespace(events=rows, last_seq=len(rows), has_more=False)

    guardrails.read_events = replay
    await cache.refresh(session)
    rebuilt = loaded_skills_context(cache.get_loaded_skill_snapshots(session.session_id))["skills"][
        0
    ]
    assert rebuilt["summary"] == "Reloaded summary"
    assert rebuilt["content_hash"] == "hash-2"
    rotated = _session("rotated-session")
    await cache.refresh(rotated)
    assert (
        loaded_skills_context(cache.get_loaded_skill_snapshots(rotated.session_id))["skills"] == []
    )
    await cache.aclose()


@pytest.mark.asyncio
async def test_session_cache_tracks_discovered_tool_handles_from_lifecycle_events() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session("session-discovery")
    handle = {
        "tool_id": "mcp:googleworkspace:get_events",
        "name": "mcp_googleworkspace__get_events",
        "callable_name": "mcp_googleworkspace__get_events",
        "scope": "session",
        "category": "mcp",
        "profile_group": "office",
        "source": {
            "type": "intaris_mcp",
            "server_name": "googleworkspace",
            "raw_tool_name": "get_events",
        },
        "capabilities": ["read"],
        "read_only": True,
        "permission_scope": "current_session_effective_inventory",
        "confidence": 12.5,
        "discovered_at": "2026-04-28T10:00:00+00:00",
    }

    await cache.append_recorded_events(
        session,
        [
            SessionEvent(
                type="lifecycle",
                data={"event": "tool_discovery", "handles": [handle]},
            )
        ],
        EventAppendResult(ok=True, count=1, first_seq=1, last_seq=1),
    )

    assert cache.get_discovered_tool_ids(session.session_id) == {"mcp:googleworkspace:get_events"}
    cached = cache.get_discovered_tool_handles(session.session_id)
    assert cached["mcp:googleworkspace:get_events"]["source"]["server_name"] == "googleworkspace"

    await cache.append_recorded_events(
        session,
        [
            SessionEvent(
                type="tool_result",
                data={
                    "tool_id": "mcp:googleworkspace:get_events",
                    "name": "mcp_googleworkspace__get_events",
                    "is_error": False,
                },
            )
        ],
        EventAppendResult(ok=True, count=1, first_seq=2, last_seq=2),
    )

    assert "mcp:googleworkspace:get_events" in cache.get_discovered_tool_ids(session.session_id)


@pytest.mark.asyncio
async def test_tool_discovery_replays_to_equivalent_warm_and_cold_cache() -> None:
    handle = {
        "tool_id": "mcp:googleworkspace:get_events",
        "name": "mcp_googleworkspace__get_events",
        "callable_name": "mcp_googleworkspace__get_events",
        "scope": "session",
        "category": "mcp",
        "profile_group": "office",
        "source": {
            "type": "intaris_mcp",
            "server_name": "googleworkspace",
            "raw_tool_name": "get_events",
        },
        "capabilities": ["read"],
        "read_only": True,
        "permission_scope": "current_session_effective_inventory",
        "confidence": 12.5,
        "discovered_at": "2026-10-21T10:00:00+00:00",
    }
    discovery = {
        "seq": 1,
        "type": "lifecycle",
        "data": {
            "event": "tool_discovery",
            "source_tool": "provider_tool_rejection_recovery",
            "reason": "provider_rejected_hidden_authorized_tool",
            "handles": [handle],
        },
    }

    warm = SessionCache(_Guardrails(), max_entries=10)
    warm_session = _session("warm-tool-discovery")
    await warm.append_recorded_events(
        warm_session,
        [SessionEvent(type="lifecycle", data=discovery["data"])],
        EventAppendResult(ok=True, count=1, first_seq=1, last_seq=1),
    )

    cold_guardrails = _Guardrails()
    cold_guardrails.read_events = AsyncMock(
        return_value=EventReadResult(events=[discovery], last_seq=1, has_more=False)
    )
    cold = SessionCache(cold_guardrails, max_entries=10)
    cold_session = _session("cold-tool-discovery")
    await cold.refresh(cold_session)

    assert warm.get_discovered_tool_handles(
        warm_session.session_id
    ) == cold.get_discovered_tool_handles(cold_session.session_id)


@pytest.mark.asyncio
async def test_session_cache_resets_transient_tools_at_step_boundary() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session("session-step-boundary")
    entry = await cache.refresh(session)
    entry.activated_skill_ids = {"planning"}
    entry.activated_skill_tool_ids_by_skill = {"planning": {"tool:planning"}}
    entry.activated_skill_tool_ids = {"tool:planning"}
    entry.discovered_tool_handles = {"tool:planning": {"name": "planning"}}
    entry.classified_inventory = {"tool:planning": "dynamic"}
    entry.skill_tool_classifications = {"planning": {"tool:planning": "dynamic"}}
    entry.last_tool_runtime_info = {"executor_id": "executor-1"}

    assert await cache.reset_step_tool_state(session.session_id)

    assert entry.activated_skill_ids == set()
    assert entry.activated_skill_tool_ids == set()
    assert entry.discovered_tool_handles == {}
    assert entry.classified_inventory == {}
    assert entry.skill_tool_classifications == {}
    assert entry.last_tool_runtime_info == {}


@pytest.mark.asyncio
async def test_store_prefix_snapshot_replaces_active_prefix() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    await cache.store_prefix_snapshot(
        session.session_id,
        [
            ImmutablePrefixEntry(
                role="developer",
                source="memory_instructions",
                content="Instructions v2",
                seq=20,
            ),
            ImmutablePrefixEntry(
                role="developer",
                source="core_memories",
                content="Core v2",
                seq=21,
            ),
        ],
        snapshot_seq=22,
        snapshot_source="repair",
        memory_policy_fingerprint="policy-v2",
        memory_policy_mode="on_demand",
    )

    assert [item.content for item in cache.get_prefix_entries(session.session_id)] == [
        "Instructions v2",
        "Core v2",
    ]
    assert cache.needs_prefix_repair(session.session_id) is False
    entry = cache.get_entry(session.session_id)
    assert entry is not None
    assert entry.memory_policy_fingerprint == "policy-v2"
    assert entry.memory_policy_mode == "on_demand"


@pytest.mark.asyncio
async def test_session_cache_restores_project_context_from_recorded_events() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    project_context = ProjectContextEntry(
        project_root="/tmp/example",
        source_path="/tmp/example/AGENTS.md",
        content="Instructions for project at /tmp/example loaded from /tmp/example/AGENTS.md.",
        content_hash="hash",
        working_directory="/tmp/example",
    )
    append_result = EventAppendResult(ok=True, count=1, first_seq=20, last_seq=20)
    await cache.append_recorded_events(
        session,
        [
            SessionEvent(
                type="developer_message",
                data=project_context_event_data(project_context, turn_id="turn-1"),
            )
        ],
        append_result,
    )

    loaded = cache.get_project_contexts(session.session_id)

    assert len(loaded) == 1
    assert loaded[0].project_root == normalize_project_path("/tmp/example")
    assert loaded[0].seq == 20


@pytest.mark.asyncio
async def test_mark_prefix_repair_needed_sets_flag() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    await cache.mark_prefix_repair_needed(session.session_id)

    assert cache.needs_prefix_repair(session.session_id) is True


@pytest.mark.asyncio
async def test_session_cache_evicts_oldest_unlocked_entry_when_full() -> None:
    guardrails = _Guardrails()
    cache = SessionCache(guardrails, max_entries=1)

    first = await cache.refresh(_session("session-1"))
    first.touched_at = 1.0

    await cache.refresh(_session("session-2"))

    assert cache.get_entry("session-1") is None
    assert cache.get_entry("session-2") is not None


@pytest.mark.asyncio
async def test_session_cache_exposes_last_llm_usage_in_context_snapshot() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    cache.update_context_usage(
        session,
        prompt_tokens=2_000,
        max_context_tokens=8_000,
        max_input_tokens=6_000,
        available_prompt_tokens=6_000,
        model="gpt-5.4",
        provider_id="proxy",
        reasoning_effort="high",
        agent_id="agent-1",
        agent_profile_id="build",
        requested_agent_profile_id="build",
        agent_profile_source="conversation",
        agent_profile_synthetic=False,
        reserve_output_tokens=1_000,
        effective_reserve_output_tokens=1_000,
        turn_id="turn-current",
        runtime_selection_revision=7,
    )
    cache.update_last_llm_usage(
        session.session_id,
        {
            "prompt_tokens": 1_500,
            "completion_tokens": 200,
            "total_tokens": 1_700,
            "cached_tokens": 1_024,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 124,
        },
    )

    usage = cache.get_context_usage(session.session_id)

    assert usage is not None
    assert usage["runtime_metadata_revision"] == 0
    assert usage["provider_id"] == "proxy"
    assert usage["reasoning_effort"] == "high"
    assert usage["agent_id"] == "agent-1"
    assert usage["agent_profile_id"] == "build"
    assert usage["requested_agent_profile_id"] == "build"
    assert usage["agent_profile_source"] == "conversation"
    assert usage["agent_profile_synthetic"] is False
    assert usage["turn_id"] == "turn-current"
    assert usage["runtime_selection_revision"] == 7
    assert usage["measurement_source"] == "projected_prompt"
    assert isinstance(usage["measured_at"], str)
    assert usage["max_input_tokens"] == 6_000
    assert usage["available_prompt_tokens"] == 6_000
    assert usage["effective_prompt_budget"] == 6_000
    assert usage["context_projection_policy"] == {
        "trigger_tokens": 5_100,
        "cross_turn_target_tokens": 1_500,
        "within_turn_target_tokens": 2_100,
        "available_prompt_tokens": 6_000,
        "cross_turn_exhaustion_tokens": 4_200,
        "within_turn_exhaustion_tokens": 4_350,
    }
    assert usage["last_llm_usage"] == {
        "prompt_tokens": 1_500,
        "completion_tokens": 200,
        "total_tokens": 1_700,
        "cached_tokens": 1_024,
        "cache_read_input_tokens": 900,
        "cache_creation_input_tokens": 124,
    }

    cache.update_last_generation_performance(
        session.session_id,
        {
            "is_local": True,
            "model": "qwen3:8b",
            "runtime": "Ollama",
            "generation_tokens_per_second": 25,
            "measured_at": "2026-07-13T12:00:00Z",
        },
    )
    performance = cache.get_last_generation_performance(session.session_id)
    assert performance is not None
    assert performance["model"] == "qwen3:8b"
    assert performance["generation_tokens_per_second"] == 25

    cache.update_last_generation_performance(session.session_id, None)
    assert cache.get_last_generation_performance(session.session_id) is None

    cache.update_context_usage(
        session,
        prompt_tokens=1_000,
        max_context_tokens=8_000,
        model="gpt-5.4",
        provider_id="proxy",
    )
    cleared_usage = cache.get_context_usage(session.session_id)

    assert cleared_usage is not None
    assert cleared_usage["reasoning_effort"] is None
    assert cleared_usage["agent_id"] is None
    assert cleared_usage["agent_profile_id"] is None
    assert cleared_usage["requested_agent_profile_id"] is None
    assert cleared_usage["agent_profile_source"] is None
    assert cleared_usage["agent_profile_synthetic"] is None


@pytest.mark.asyncio
async def test_session_cache_calibrates_latest_compatible_prompt_estimate() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    await cache.refresh(session)

    assert cache.apply_prompt_token_calibration(
        session.session_id,
        raw_prompt_tokens=1_000,
        provider_id="anthropic",
        model="claude-opus-5",
        estimator_identity="litellm:1.82.6:anthropic:litellm_native:v1",
    ) == (1_000, None)

    calibration = cache.update_prompt_token_calibration(
        session.session_id,
        provider_id="anthropic",
        model="claude-opus-5",
        estimator_identity="litellm:1.82.6:anthropic:litellm_native:v1",
        raw_prompt_tokens=1_000,
        actual_prompt_tokens=1_560,
        source_request_id="llmr_123",
    )

    assert calibration is not None
    assert calibration["observed_ratio"] == 1.56
    assert (
        cache.apply_prompt_token_calibration(
            session.session_id,
            raw_prompt_tokens=2_000,
            provider_id="anthropic",
            model="claude-opus-5",
            estimator_identity="litellm:1.82.6:anthropic:litellm_native:v1",
        )[0]
        == 3_120
    )
    assert cache.apply_prompt_token_calibration(
        session.session_id,
        raw_prompt_tokens=2_000,
        provider_id="codex",
        model="gpt-5.6-sol",
        estimator_identity="litellm:1.82.6:openai:tiktoken:v1",
    ) == (2_000, None)

    cache.update_prompt_token_calibration(
        session.session_id,
        provider_id="codex",
        model="gpt-5.6-sol",
        estimator_identity="litellm:1.82.6:openai:tiktoken:v1",
        raw_prompt_tokens=1_100,
        actual_prompt_tokens=1_000,
        source_request_id="llmr_456",
    )
    calibrated, latest = cache.apply_prompt_token_calibration(
        session.session_id,
        raw_prompt_tokens=2_000,
        provider_id="codex",
        model="gpt-5.6-sol",
        estimator_identity="litellm:1.82.6:openai:tiktoken:v1",
    )
    assert calibrated == 2_000
    assert latest is not None
    assert latest["observed_ratio"] < 1
    assert latest["applied_ratio"] == 1


@pytest.mark.asyncio
async def test_a_matching_runtime_calibration_applies_when_the_recorded_one_is_for_another_model() -> (
    None
):
    """Model B answered last, but its event had no room for the calibration field."""

    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session()
    entry = await cache.refresh(session)
    recorded_a = {
        "provider_id": "anthropic",
        "model": "claude-opus-5",
        "estimator_identity": "est:anthropic",
        "observed_ratio": 1.56,
        "applied_ratio": 1.56,
        "source_request_id": "llmr_a",
    }
    seq = entry.last_event_seq + 1
    await cache.append_recorded_events(
        session,
        [
            SessionEvent(
                type="assistant_message",
                data={"content": "answer", "prompt_token_calibration": recorded_a},
            )
        ],
        EventAppendResult(ok=True, count=1, first_seq=seq, last_seq=seq),
    )
    cache.update_prompt_token_calibration(
        session.session_id,
        provider_id="codex",
        model="gpt-5.6-sol",
        estimator_identity="est:openai",
        raw_prompt_tokens=1_000,
        actual_prompt_tokens=1_250,
        source_request_id="llmr_b",
    )

    calibrated_b, used_b = cache.apply_prompt_token_calibration(
        session.session_id,
        raw_prompt_tokens=2_000,
        provider_id="codex",
        model="gpt-5.6-sol",
        estimator_identity="est:openai",
    )
    calibrated_a, used_a = cache.apply_prompt_token_calibration(
        session.session_id,
        raw_prompt_tokens=1_000,
        provider_id="anthropic",
        model="claude-opus-5",
        estimator_identity="est:anthropic",
    )

    assert (calibrated_b, used_b and used_b["source_request_id"]) == (2_500, "llmr_b")
    assert (calibrated_a, used_a and used_a["source_request_id"]) == (1_560, "llmr_a")


@pytest.mark.asyncio
async def test_runtime_diagnostics_write_through_and_hydrate_from_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RedisService("")
    redis_set = AsyncMock(return_value=True)
    redis_eval = AsyncMock(side_effect=[1, 1, 1])
    redis_get = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "set", redis_set)
    monkeypatch.setattr(service, "eval", redis_eval)
    monkeypatch.setattr(service, "get", redis_get)
    session = _session("session-runtime-diagnostics")
    writer = SessionCache(_Guardrails(), max_entries=10, redis_service=service)
    await writer.refresh(session)
    redis_set.reset_mock()

    payload_holder: dict[str, bytes] = {}
    reader_service = RedisService("")
    redis_get = AsyncMock(
        side_effect=lambda key: (
            payload_holder.get("runtime") if "session-runtime:v1" in key else None
        )
    )
    monkeypatch.setattr(reader_service, "get", redis_get)
    reader = SessionCache(_Guardrails(), max_entries=10, redis_service=reader_service)
    await reader.refresh(session)
    reader.update_context_usage(
        session,
        prompt_tokens=100,
        max_context_tokens=1_000,
        model="stale-model",
    )

    writer.update_context_usage(
        session,
        prompt_tokens=2_000,
        max_context_tokens=8_000,
        model="gpt-5.6-luna",
        provider_id="proxy",
    )
    writer.update_last_llm_usage(
        session.session_id,
        {"prompt_tokens": 1_500, "completion_tokens": 200, "total_tokens": 1_700},
    )
    writer.update_prompt_token_calibration(
        session.session_id,
        provider_id="proxy",
        model="gpt-5.6-luna",
        estimator_identity="litellm:1.82.6:openai:litellm_native:v1",
        raw_prompt_tokens=1_000,
        actual_prompt_tokens=1_500,
        source_request_id="llmr_cross_replica",
    )
    await writer.persist_runtime_metadata(session.session_id)

    assert redis_eval.await_count == 3
    payload_write = redis_eval.await_args_list[2]
    assert "session-runtime:v1" in payload_write.kwargs["keys"][0]
    payload = payload_write.kwargs["args"][1]
    assert isinstance(payload, bytes)
    payload_holder["runtime"] = payload
    await reader.ensure_runtime_metadata(session)

    usage = reader.get_context_usage(session.session_id)
    assert usage is not None
    assert usage["runtime_metadata_revision"] == 1
    assert usage["prompt_tokens"] == 2_000
    assert usage["max_context_tokens"] == 8_000
    assert usage["model"] == "gpt-5.6-luna"
    assert usage["last_llm_usage"]["total_tokens"] == 1_700
    calibrated, calibration = reader.apply_prompt_token_calibration(
        session.session_id,
        raw_prompt_tokens=2_000,
        provider_id="proxy",
        model="gpt-5.6-luna",
        estimator_identity="litellm:1.82.6:openai:litellm_native:v1",
    )
    assert calibrated == 3_000
    assert calibration is not None
    assert calibration["source_request_id"] == "llmr_cross_replica"


@pytest.mark.asyncio
async def test_runtime_frame_from_a_replica_without_the_session_carries_the_full_context_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replica that never ran the session still reports every meter value."""

    from cognis.api.chat_v2.sync import runtime_input_from_scheduler

    session = _session("session-other-replica")
    writer_service = RedisService("")
    monkeypatch.setattr(writer_service, "set", AsyncMock(return_value=True))
    writer_eval = AsyncMock(side_effect=[1, 1, 1])
    monkeypatch.setattr(writer_service, "eval", writer_eval)
    monkeypatch.setattr(writer_service, "get", AsyncMock(return_value=None))
    writer = SessionCache(_Guardrails(), max_entries=10, redis_service=writer_service)
    await writer.refresh(session)
    writer.update_context_usage(
        session,
        prompt_tokens=625_520,
        max_context_tokens=1_000_000,
        available_prompt_tokens=839_232,
        model="claude-opus-5-5",
        provider_id="anthropic",
        explicit_prompt_cache=True,
        prompt_cache_keepalive_turn_id="turn-1",
    )
    confirmed_at = time.time() - 120
    writer.note_prompt_cache_observation(
        session.session_id,
        prompt_cache_observation(
            provider_id="anthropic",
            model="claude-opus-5-5",
            ttl="1h",
            usage={"prompt_tokens": 625_520, "cache_read_input_tokens": 600_000},
            completed_at=confirmed_at,
        ),
    )
    writer.note_context_projection(
        session.session_id,
        phase="within_turn",
        before_prompt_tokens=720_000,
        after_prompt_tokens=300_000,
    )
    writer.note_projection_recovery(session.session_id)
    await writer.persist_runtime_metadata(session.session_id)
    stored = writer_eval.await_args_list[-1].kwargs["args"][1]

    reader_service = RedisService("")
    monkeypatch.setattr(
        reader_service,
        "get",
        AsyncMock(side_effect=lambda key: stored if "session-runtime:v1" in key else None),
    )
    reader = SessionCache(_Guardrails(), max_entries=10, redis_service=reader_service)

    runtime = await runtime_input_from_scheduler(
        conversation_id="conversation-other-replica",
        active_session_id=session.session_id,
        turn_scheduler=None,
        session_cache=reader,
    )

    usage = runtime.context_usage
    assert usage is not None
    assert usage["prompt_tokens"] == 625_520
    assert usage["available_prompt_tokens"] == 839_232
    # 85%, 25% and 35% of the budget, rounded down; the exhaustion points lie
    # three quarters of the way from each target to the trigger.
    assert usage["context_projection_policy"] == {
        "available_prompt_tokens": 839_232,
        "trigger_tokens": 713_347,
        "cross_turn_target_tokens": 209_808,
        "within_turn_target_tokens": 293_731,
        "cross_turn_exhaustion_tokens": 587_462,
        "within_turn_exhaustion_tokens": 608_443,
    }
    cache = usage["prompt_cache"]
    assert cache["mode"] == "explicit"
    assert cache["state"] == "warm"
    assert cache["ttl_seconds"] == 3_600
    assert cache["confirmed_at"] == pytest.approx(confirmed_at)
    assert cache["cold_after"] == pytest.approx(confirmed_at + 3_660)
    assert cache["keepalive_active"] is True
    projection = usage["last_projection"]
    assert (projection["phase"], projection["before_prompt_tokens"]) == ("within_turn", 720_000)
    assert projection["after_prompt_tokens"] == 300_000
    assert usage["projection_recoveries"] == 1


@pytest.mark.asyncio
async def test_ending_a_turn_clears_the_keepalive_flag() -> None:
    session = _session("session-keepalive")
    cache = SessionCache(_Guardrails(), max_entries=10)
    await cache.refresh(session)
    cache.update_context_usage(
        session,
        prompt_tokens=10_000,
        max_context_tokens=200_000,
        available_prompt_tokens=168_000,
        model="gpt-5",
        provider_id="openai",
        explicit_prompt_cache=False,
        prompt_cache_keepalive_turn_id="turn-1",
    )

    await cache.end_prompt_cache_keepalive(session.session_id)

    usage = cache.get_context_usage(session.session_id)
    assert usage is not None
    assert usage["prompt_cache"] == {"mode": "provider_managed", "keepalive_active": False}


@pytest.mark.asyncio
async def test_runtime_diagnostics_reject_delayed_older_redis_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RedisService("")
    revision = 0
    stored_payload: bytes | None = None

    async def fake_eval(
        script: str,
        *,
        keys: tuple[str, ...],
        args: tuple[object, ...],
    ) -> int:
        nonlocal revision, stored_payload
        if "INCR" in script:
            revision += 1
            return revision
        candidate_revision = int(args[0])
        candidate_payload = args[1]
        assert isinstance(candidate_payload, bytes)
        if candidate_revision == 1:
            await asyncio.sleep(0.01)
        current_revision = (
            int(json.loads(stored_payload.decode("utf-8"))["revision"])
            if stored_payload is not None
            else 0
        )
        if current_revision >= candidate_revision:
            return 0
        stored_payload = candidate_payload
        return 1

    monkeypatch.setattr(service, "eval", fake_eval)
    monkeypatch.setattr(service, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "set", AsyncMock(return_value=True))
    session = _session("session-runtime-ordering")
    older = SessionCache(_Guardrails(), max_entries=10, redis_service=service)
    newer = SessionCache(_Guardrails(), max_entries=10, redis_service=service)
    await older.refresh(session)
    await newer.refresh(session)
    older.update_context_usage(
        session,
        prompt_tokens=100,
        max_context_tokens=8_000,
        model="older",
    )
    newer.update_context_usage(
        session,
        prompt_tokens=200,
        max_context_tokens=8_000,
        model="newer",
    )

    await asyncio.gather(
        older.persist_runtime_metadata(session.session_id),
        newer.persist_runtime_metadata(session.session_id),
    )

    assert stored_payload is not None
    stored = json.loads(stored_payload.decode("utf-8"))
    assert stored["revision"] == 2
    assert stored["last_prompt_tokens"] == 200


@pytest.mark.asyncio
async def test_prompt_cache_observation_publication_reports_whether_other_replicas_see_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RedisService("")
    runtime_payloads: list[bytes] = []
    revision = 0
    redis_available = True

    async def fake_eval(script: str, *, keys: tuple[str, ...], args: tuple[object, ...]) -> int:
        nonlocal revision
        if not redis_available:
            raise ConnectionError("redis unavailable")
        if "session-runtime:v1" not in keys[0]:
            return 0
        if "INCR" in script:
            revision += 1
            return revision
        payload = args[1]
        assert isinstance(payload, bytes)
        runtime_payloads.append(payload)
        return 1

    monkeypatch.setattr(service, "eval", fake_eval)
    monkeypatch.setattr(service, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "set", AsyncMock(return_value=True))
    session = _session("session-prompt-cache-publication")
    cache = SessionCache(_Guardrails(), max_entries=10, redis_service=service)
    await cache.refresh(session)
    observation = {"ttl_seconds": 300.0, "completed_at": 1_000.0, "cache_read_tokens": 5_000}

    assert await cache.publish_prompt_cache_observation(session.session_id, observation)
    shared = json.loads(runtime_payloads[-1].decode("utf-8"))
    assert shared["context_metadata"]["prompt_cache"] == observation

    redis_available = False
    assert not await cache.publish_prompt_cache_observation(
        session.session_id, {**observation, "completed_at": 1_240.0}
    )
    assert not await cache.publish_prompt_cache_observation("session-not-cached", observation)


@pytest.mark.asyncio
async def test_classified_inventory_memo_round_trip() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session("session-memo")
    await cache.refresh(session)

    assert cache.get_classified_inventory(session.session_id, "fp1") is None

    cache.set_classified_inventory(session.session_id, "fp1", ["a", "b"])
    assert cache.get_classified_inventory(session.session_id, "fp1") == ["a", "b"]

    # Different fingerprint must miss; the memo bounds itself to the
    # latest fingerprint to prevent unbounded growth from rotating
    # inventories within the same session.
    cache.set_classified_inventory(session.session_id, "fp2", ["c"])
    assert cache.get_classified_inventory(session.session_id, "fp1") is None
    assert cache.get_classified_inventory(session.session_id, "fp2") == ["c"]


@pytest.mark.asyncio
async def test_invalidate_classified_inventory_clears_memo() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    session = _session("session-memo")
    await cache.refresh(session)

    cache.set_classified_inventory(session.session_id, "fp1", ["a"])
    cache.invalidate_classified_inventory(session.session_id)

    assert cache.get_classified_inventory(session.session_id, "fp1") is None


# ---------------------------------------------------------------------------
# active_thinking lifecycle — reconnect re-injection bug regression tests
# ---------------------------------------------------------------------------


def test_clear_active_thinking_removes_state() -> None:
    """clear_active_thinking removes all blocks for a session."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-thinking-clear"

    # Seed an incomplete thinking block (simulates a cancelled turn)
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk1",
        delta="partial content",
        title="Thinking",
        complete=False,
    )
    assert cache.active_thinking_snapshots(session_id) != []

    # clear_active_thinking must remove it
    cache.clear_active_thinking(session_id)
    assert cache.active_thinking_snapshots(session_id) == []


def test_discard_incomplete_active_thinking_drops_failed_attempt_blocks() -> None:
    """Mid-stream retry: the failed attempt's incomplete blocks are dropped,
    but the retried attempt's deltas are NOT blocked (unlike clear)."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-thinking-retry"

    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="thk_attempt1_1",
        delta="partial reasoning",
        title="Thinking",
        complete=False,
    )
    assert cache.active_thinking_snapshots(session_id) != []

    cache.discard_incomplete_active_thinking(session_id)
    assert cache.active_thinking_snapshots(session_id) == []

    # The retried attempt's new blocks must flow (turn NOT marked cleared).
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="thk_attempt2_1",
        delta="fresh reasoning",
        title="Thinking",
        complete=False,
    )
    snapshots = cache.active_thinking_snapshots(session_id)
    assert len(snapshots) == 1
    assert [block["block_id"] for block in snapshots[0]["blocks"]] == ["thk_attempt2_1"]


def test_discard_incomplete_active_thinking_is_idempotent() -> None:
    cache = SessionCache(_Guardrails(), max_entries=10)
    cache.discard_incomplete_active_thinking("sess-nonexistent")
    assert cache.active_thinking_snapshots("sess-nonexistent") == []


def test_clear_active_thinking_is_idempotent() -> None:
    """clear_active_thinking on an already-empty session is a no-op."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    # Should not raise even if session has no active thinking
    cache.clear_active_thinking("sess-nonexistent")
    assert cache.active_thinking_snapshots("sess-nonexistent") == []


def test_clear_active_thinking_does_not_affect_other_sessions() -> None:
    """clear_active_thinking only clears the specified session."""
    cache = SessionCache(_Guardrails(), max_entries=10)

    cache.update_active_thinking(
        "sess-a",
        message_id="msg1",
        turn_id="turn1",
        block_id="blk1",
        delta="content a",
        title="Thinking A",
        complete=False,
    )
    cache.update_active_thinking(
        "sess-b",
        message_id="msg2",
        turn_id="turn2",
        block_id="blk2",
        delta="content b",
        title="Thinking B",
        complete=False,
    )

    cache.clear_active_thinking("sess-a")

    assert cache.active_thinking_snapshots("sess-a") == []
    assert cache.active_thinking_snapshots("sess-b") != []


def test_active_thinking_cleared_by_complete_true() -> None:
    """Normal drain path: complete=True removes the block (existing behaviour)."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-drain"

    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk1",
        delta="content",
        title="Thinking",
        complete=False,
    )
    assert cache.active_thinking_snapshots(session_id) != []

    # Drain with complete=True (normal finalize_thinking path)
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk1",
        delta="",
        title="Thinking",
        complete=True,
    )
    assert cache.active_thinking_snapshots(session_id) == []


def test_active_thinking_snapshots_empty_after_clear_then_new_turn() -> None:
    """After clear, a new turn can populate active_thinking normally."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-new-turn"

    # Old turn leaves stale state
    cache.update_active_thinking(
        session_id,
        message_id="old-msg",
        turn_id="old-turn",
        block_id="blk-old",
        delta="stale content",
        title="Old Thinking",
        complete=False,
    )
    cache.clear_active_thinking(session_id)

    # New turn starts
    cache.update_active_thinking(
        session_id,
        message_id="new-msg",
        turn_id="new-turn",
        block_id="blk-new",
        delta="fresh content",
        title="New Thinking",
        complete=False,
    )
    snapshots = cache.active_thinking_snapshots(session_id)
    assert len(snapshots) == 1
    assert snapshots[0]["message_id"] == "new-msg"
    assert snapshots[0]["blocks"][0]["block_id"] == "blk-new"


# ---------------------------------------------------------------------------
# first_block_id anchor stability (the fix for duplicate thinking blocks)
# ---------------------------------------------------------------------------


def test_first_block_id_anchor_set_on_first_block() -> None:
    """The anchor is set to the first block_id ever added to the state."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-anchor"

    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_first",
        delta="content",
        title="Thinking",
        complete=False,
    )
    meta = cache.get_active_thinking_metadata(session_id)
    assert meta is not None
    assert meta["first_block_id"] == "blk_first"


def test_first_block_id_anchor_stable_after_second_block_added() -> None:
    """The anchor does not change when a second block is added."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-anchor-stable"

    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_first",
        delta="block 1 content",
        title="T",
        complete=False,
    )
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_second",
        delta="block 2 content",
        title="T",
        complete=False,
    )
    meta = cache.get_active_thinking_metadata(session_id)
    assert meta is not None
    assert meta["first_block_id"] == "blk_first"  # anchor unchanged


def test_first_block_id_anchor_stable_after_first_block_completes_and_is_popped() -> None:
    """THE KEY TEST: anchor stays blk_first even after blk_first is popped.

    This is the exact scenario that caused duplicate thinking blocks:
    - blk_first streams, then completes → popped from state.blocks
    - blk_second becomes blocks[0]
    - Without the anchor, the runtime projector would use blk_second as
      first_block_id → id changes → orphan (stuck) + duplicate.
    - With the anchor, first_block_id stays blk_first throughout.
    """
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-pop-stable"

    # blk_first streams
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_first",
        delta="block 1",
        title="T",
        complete=False,
    )
    # blk_second starts streaming
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_second",
        delta="block 2",
        title="T",
        complete=False,
    )
    # blk_first completes → popped from state.blocks
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_first",
        delta="",
        title="T",
        complete=True,
    )

    # State still exists (not removed when blocks empty — retained for anchor)
    meta = cache.get_active_thinking_metadata(session_id)
    assert meta is not None, "State must be retained after first block pops"
    # Anchor must still be blk_first, not blk_second
    assert meta["first_block_id"] == "blk_first", (
        f"Anchor shifted to {meta['first_block_id']!r} after pop — "
        "this would cause duplicate thinking blocks"
    )
    # Phase must be preserved
    assert meta["assistant_phase_index"] == 0

    # active_thinking_snapshots still returns blk_second (the live block)
    snapshots = cache.active_thinking_snapshots(session_id)
    assert len(snapshots) == 1
    assert snapshots[0]["blocks"][0]["block_id"] == "blk_second"
    # And the snapshot carries the stable anchor
    assert snapshots[0]["first_block_id"] == "blk_first"


def test_first_block_id_anchor_reset_on_new_message_id() -> None:
    """Anchor resets when a new message_id/turn starts (new segment)."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-anchor-reset"

    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_old",
        delta="old",
        title="T",
        complete=False,
    )
    # New message_id → state recreated → anchor reset
    cache.update_active_thinking(
        session_id,
        message_id="msg2",
        turn_id="turn2",
        block_id="blk_new",
        delta="new",
        title="T",
        complete=False,
    )
    meta = cache.get_active_thinking_metadata(session_id)
    assert meta is not None
    assert meta["first_block_id"] == "blk_new"
    assert meta["message_id"] == "msg2"


def test_get_active_thinking_metadata_returns_none_when_no_state() -> None:
    """Returns None when no active thinking state exists."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    assert cache.get_active_thinking_metadata("sess-nonexistent") is None


def test_get_active_thinking_metadata_returns_phase_after_all_blocks_popped() -> None:
    """Metadata (phase + anchor) is accessible even after all blocks are popped.

    This is the PATH B fix: the on_thinking finalize handler reads the metadata
    to emit the correct thinking item id even when active_thinking_snapshots
    returns [] (all blocks completed and popped).
    """
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-pathb"

    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_only",
        delta="content",
        title="T",
        complete=False,
        assistant_phase_index=2,
    )
    # Block completes → popped
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk_only",
        delta="",
        title="T",
        complete=True,
        assistant_phase_index=2,
    )

    # active_thinking_snapshots returns [] (no live blocks)
    assert cache.active_thinking_snapshots(session_id) == []

    # But metadata is still accessible for PATH B
    meta = cache.get_active_thinking_metadata(session_id)
    assert meta is not None
    assert meta["assistant_phase_index"] == 2
    assert meta["first_block_id"] == "blk_only"
    assert meta["message_id"] == "msg1"


# ---------------------------------------------------------------------------
# Cancel teardown guards (Issue B)
# ---------------------------------------------------------------------------


def test_update_active_thinking_blocked_after_clear_for_same_turn() -> None:
    """A late thinking delta must not re-create state for a torn-down turn.

    This is the cancel-teardown race: clear_active_thinking runs (turn cancelled),
    then a late thinking delta arrives (from the coalesce buffer). Without the
    guard, update_active_thinking would re-create the state, causing the thinking
    block to stream in after cancel and the runtime snapshot to re-emit it.
    """
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-cancel-guard"

    # Turn starts, thinking streams
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk1",
        delta="thinking...",
        title="T",
        complete=False,
    )
    assert cache.active_thinking_snapshots(session_id) != []

    # Turn cancelled → clear_active_thinking records the turn
    cache.clear_active_thinking(session_id)
    assert cache.active_thinking_snapshots(session_id) == []

    # Late thinking delta arrives after cancel (the coalesce race)
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk1",
        delta="late delta",
        title="T",
        complete=False,
    )
    # Must remain empty — the guard blocked re-creation
    assert cache.active_thinking_snapshots(session_id) == [], (
        "Late thinking delta re-created state after cancel — "
        "this would cause thinking to stream in after cancel"
    )


def test_update_active_thinking_allowed_for_new_turn_after_cancel() -> None:
    """A new turn can start normally after a previous turn was cancelled."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-new-turn-after-cancel"

    # Old turn cancelled
    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn1",
        block_id="blk1",
        delta="old",
        title="T",
        complete=False,
    )
    cache.clear_active_thinking(session_id)

    # New turn starts (different turn_id)
    cache.update_active_thinking(
        session_id,
        message_id="msg2",
        turn_id="turn2",
        block_id="blk2",
        delta="new thinking",
        title="T",
        complete=False,
    )
    snapshots = cache.active_thinking_snapshots(session_id)
    assert len(snapshots) == 1
    assert snapshots[0]["message_id"] == "msg2"


def test_clear_active_thinking_records_cleared_turn_id() -> None:
    """clear_active_thinking records the (session_id, turn_id) for the guard."""
    cache = SessionCache(_Guardrails(), max_entries=10)
    session_id = "sess-record-turn"

    cache.update_active_thinking(
        session_id,
        message_id="msg1",
        turn_id="turn_abc",
        block_id="blk1",
        delta="content",
        title="T",
        complete=False,
    )
    cache.clear_active_thinking(session_id)

    # The cleared turn is recorded
    assert (session_id, "turn_abc") in cache._cleared_thinking_turns


class _PagedGuardrails:
    """Scripted Intaris reads: each call pops the next page for its after_seq."""

    def __init__(self, script: list[object]) -> None:
        self.script = list(script)
        self.calls: list[int] = []

    async def read_events(self, session_id: str, after_seq: int = 0, **_: object) -> object:
        del session_id
        self.calls.append(after_seq)
        if not self.script:
            raise AssertionError("unexpected read")
        page = self.script.pop(0)
        if isinstance(page, Exception):
            raise page
        return page


def _page(
    seqs: list[int], *, last_seq: int, has_more: bool = False, fallback: bool = False
) -> EventReadResult:
    return EventReadResult(
        events=[
            {"seq": seq, "type": "user_message", "data": {"content": f"m{seq}"}} for seq in seqs
        ],
        last_seq=last_seq,
        has_more=has_more,
        missing_stream_fallback_used=fallback,
    )


@pytest.mark.asyncio
async def test_missing_stream_fallback_fails_closed_on_cold_load() -> None:
    guardrails = _PagedGuardrails([_page([], last_seq=0, fallback=True)])
    cache = SessionCache(guardrails)

    with pytest.raises(CanonicalHistoryUnavailable):
        await cache.refresh(_session("session-cold"))

    entry = cache.get_entry("session-cold")
    assert entry is not None
    assert entry.initialized is False
    assert entry.canonical_stale is True
    assert entry.events == []
    await cache.aclose()


@pytest.mark.asyncio
async def test_missing_stream_fallback_keeps_existing_history_and_fails_closed() -> None:
    guardrails = _PagedGuardrails(
        [
            _page([1, 2, 3], last_seq=3),
            _page([], last_seq=0, fallback=True),
            # Recovery must rebuild the full stream, including any prior gaps.
            _page([1, 2, 3, 4], last_seq=4),
        ]
    )
    cache = SessionCache(guardrails)
    session = _session("session-warm")
    warmed = await cache.refresh(session)
    assert [event.seq for event in warmed.events] == [1, 2, 3]

    # The tenant-mismatch 404 on a warm refresh must not be treated as "no new events".
    with pytest.raises(CanonicalHistoryUnavailable):
        await cache.refresh(session)
    entry = cache.get_entry("session-warm")
    assert entry is not None
    assert entry.canonical_stale is True
    assert [event.seq for event in entry.events] == [1, 2, 3], "existing evidence retained"

    # A later complete read clears the stale flag.
    recovered = await cache.refresh(session)
    assert recovered.canonical_stale is False
    assert [event.seq for event in recovered.events] == [1, 2, 3, 4]
    assert guardrails.calls == [0, 3, 0]
    await cache.aclose()


@pytest.mark.asyncio
async def test_watermark_is_the_applied_seq_not_the_server_high_water() -> None:
    # Intaris computes last_seq after the page; an append that landed between
    # the two server calls must be fetched on the next refresh, not skipped.
    guardrails = _PagedGuardrails(
        [
            _page([1, 2], last_seq=3),
            _page([3], last_seq=3),
            # Prefix-rebuild full read issued by the warm refresh.
            _page([1, 2, 3], last_seq=3),
        ]
    )
    cache = SessionCache(guardrails)
    session = _session("session-watermark")
    entry = await cache.refresh(session)
    assert entry.last_event_seq == 2
    entry = await cache.refresh(session)
    assert [event.seq for event in entry.events] == [1, 2, 3]
    assert entry.last_event_seq == 3
    assert guardrails.calls == [0, 2, 0]
    await cache.aclose()


@pytest.mark.asyncio
async def test_paged_reads_apply_all_or_nothing() -> None:
    guardrails = _PagedGuardrails(
        [
            _page([1, 2], last_seq=5, has_more=True),
            _page([3, 4, 5], last_seq=5),
        ]
    )
    cache = SessionCache(guardrails)
    entry = await cache.refresh(_session("session-paged"))
    assert [event.seq for event in entry.events] == [1, 2, 3, 4, 5]
    assert guardrails.calls == [0, 2]
    await cache.aclose()

    failing = _PagedGuardrails(
        [
            _page([1, 2], last_seq=5, has_more=True),
            RuntimeError("page 2 failed"),
        ]
    )
    cache = SessionCache(failing)
    with pytest.raises(RuntimeError, match="page 2 failed"):
        await cache.refresh(_session("session-paged-fail"))
    entry = cache.get_entry("session-paged-fail")
    assert entry is not None
    assert entry.events == [], "no partial page may be published"
    assert entry.initialized is False
    assert entry.canonical_stale is True
    await cache.aclose()

    stuck = _PagedGuardrails(
        [_page([1], last_seq=9, has_more=True), _page([], last_seq=9, has_more=True)]
    )
    cache = SessionCache(stuck)
    with pytest.raises(EventPaginationError):
        await cache.refresh(_session("session-paged-stuck"))
    entry = cache.get_entry("session-paged-stuck")
    assert entry is not None and entry.events == [] and entry.canonical_stale is True
    await cache.aclose()


@pytest.mark.asyncio
async def test_history_shrink_diagnostic_fires_only_without_compaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    guardrails = _PagedGuardrails([_page([1, 2, 3, 4], last_seq=4)])
    cache = SessionCache(guardrails)
    session = _session("session-shrink")
    entry = await cache.refresh(session)
    events = list(entry.events)

    caplog.set_level("WARNING", logger="cognis.core.session_cache")
    cache.record_assembled_history(session.session_id, events, estimator_identity="est:v1")
    cache.record_assembled_history(session.session_id, events, estimator_identity="est:v1")
    assert not [r for r in caplog.records if "shrank" in r.getMessage()]

    # Same compaction boundary, half the events gone -> warn with both digests.
    cache.record_assembled_history(session.session_id, events[3:], estimator_identity="est:v1")
    shrink = [r for r in caplog.records if "shrank" in r.getMessage()]
    assert len(shrink) == 1
    extra = shrink[0].extra_data  # type: ignore[attr-defined]
    assert extra["previous"]["event_count"] == 4
    assert extra["current"]["event_count"] == 1
    assert extra["current"]["first_seq"] == 4
    assert extra["current"]["estimator_identity"] == "est:v1"

    # A compaction between two assemblies legitimately drops history: no warning.
    caplog.clear()
    cache.record_assembled_history(session.session_id, events, estimator_identity="est:v1")
    entry.last_compaction_seq = 3
    cache.record_assembled_history(session.session_id, events[3:], estimator_identity="est:v1")
    assert not [r for r in caplog.records if "shrank" in r.getMessage()]
    await cache.aclose()


# What the Intaris receiver counts per character of event text (intaris@5d913b80,
# api/schemas.py SessionEvent: len(json.dumps(data, separators=(",", ":"))) <= 1 MiB):
# "é" -> \u00e9 (6), "😀" -> \ud83d\ude00 (12), '"' -> \" (2), newline -> \n (2).
_ESCAPED_RUN = 'é😀"\n'
_ESCAPED_RUN_CHARS = 6 + 12 + 2 + 2
_INTARIS_LIMIT = 1_048_576
_CALIBRATION = {
    "provider_id": "anthropic",
    "model": "claude-opus-5-5",
    "estimator_identity": "litellm:1.82.6:anthropic:litellm_native:v1",
    "observed_ratio": 1.5565938274920174,
    "applied_ratio": 1.5565938274920174,
    "raw_prompt_tokens": 430453,
    "actual_prompt_tokens": 670007,
    "source_request_id": "llmr_d8e8bd4ec467",
    "updated_at": "2026-11-19T01:05:12.679543+00:00",
}


def _response_event(content: str) -> dict[str, object]:
    return {"content": content, "turn_id": "turn_1", "prompt_token_calibration": dict(_CALIBRATION)}


def _content_filling_limit() -> str:
    """Escaped and multibyte text that makes the event exactly as long as Intaris allows."""

    # Every other character of the event is ASCII and counts once.
    frame = len(json.dumps(_response_event(""), separators=(",", ":")))
    runs, rest = divmod(_INTARIS_LIMIT - frame, _ESCAPED_RUN_CHARS)
    return _ESCAPED_RUN * runs + "a" * rest


def test_calibration_is_kept_on_an_event_exactly_at_the_intaris_limit() -> None:
    data = _response_event(_content_filling_limit())

    drop_prompt_token_calibration_if_oversized(data)

    assert data["prompt_token_calibration"] == _CALIBRATION


def test_calibration_is_dropped_when_the_event_would_exceed_the_intaris_limit() -> None:
    content = _content_filling_limit() + "é"
    data = _response_event(content)
    # Its UTF-8 size is far below the limit; Intaris counts the escapes.
    assert len(json.dumps(data, ensure_ascii=False).encode()) < _INTARIS_LIMIT * 0.6

    drop_prompt_token_calibration_if_oversized(data)

    assert data == {"content": content, "turn_id": "turn_1"}
