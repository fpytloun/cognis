"""Replicas that understand newer projection decisions never trust state written by older ones."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.core.redis_service import RedisService
from cognis.core.session_cache import SessionCache
from cognis.models.session import SessionModel

SESSION = "session-rolling"
NO_COPY_DECISION = {
    "call_id": "c1",
    "operation": "compact_result",
    "rendering_policy_version": 3,
    "parameters": {"recovery_kind": 2},
}
PRIOR_THINKING_DECISION = {
    "event_seq": 6,
    "operation": "omit_prior_thinking",
    "rendering_policy_version": 1,
    "parameters": {"event_seq": 6},
}


class _Intaris:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = [
            {"seq": 1, "type": "user_message", "data": {"content": "a"}},
            {"seq": 2, "type": "tool_call", "data": {"call_id": "c1", "name": "get_subsession"}},
            {"seq": 3, "type": "tool_result", "data": {"call_id": "c1", "result": "x" * 400}},
            {"seq": 4, "type": "assistant_message", "data": {"content": "ok"}},
            {
                "seq": 5,
                "type": "lifecycle",
                "data": {"event": "context_projection", "decisions": [NO_COPY_DECISION]},
            },
            {"seq": 6, "type": "user_message", "data": {"content": "b"}},
            {
                "seq": 7,
                "type": "lifecycle",
                "data": {"event": "context_projection", "decisions": [PRIOR_THINKING_DECISION]},
            },
        ]

    async def read_events(self, *_args: Any, after_seq: int = 0, **_kwargs: Any) -> Any:
        selected = [event for event in self.events if event["seq"] > after_seq]
        return SimpleNamespace(events=selected, last_seq=self.events[-1]["seq"], has_more=False)


def _redis(values: dict[str, bytes], monkeypatch: pytest.MonkeyPatch) -> RedisService:
    service = RedisService("")

    async def get(key: str) -> bytes | None:
        return values.get(key)

    async def set_(key: str, value: bytes, *, ttl_seconds: int) -> bool:
        del ttl_seconds
        values[key] = value
        return True

    async def eval_(script: str, *, keys: tuple[str, ...], args: tuple[object, ...]) -> int:
        del script
        current = values.get(keys[0])
        if current is not None and json.loads(current)["generation"] != args[0]:
            return 0
        if current is None and args[0]:
            return 0
        values[keys[0]] = args[3]  # type: ignore[assignment]
        return 1

    async def delete(key: str) -> None:
        values.pop(key, None)

    monkeypatch.setattr(service, "get", get)
    monkeypatch.setattr(service, "set", set_)
    monkeypatch.setattr(service, "eval", eval_)
    monkeypatch.setattr(service, "delete", delete)
    return service


def _session() -> SessionModel:
    return SessionModel(
        session_id=SESSION,
        intaris_session_id=SESSION,
        conversation_id="conv",
        user_email="user@example.com",
        agent_id="agent",
    )


async def _cold_decisions(intaris: _Intaris) -> dict[str, list[dict[str, Any]]]:
    cache = SessionCache(intaris)
    await cache.refresh(_session())
    return cache.get_projection_decisions(SESSION)


def _old_replica_write(values: dict[str, bytes], new_key: str, old_version: str) -> None:
    """Publish what an older replica writes: same events, newer decisions dropped."""

    metadata = json.loads(values[new_key])
    metadata["projection_decisions"] = {}
    metadata["generation"] = "old-replica"
    metadata["last_event_seq"] = 8
    values[f"cognis:session-cache:{old_version}:{SESSION}"] = json.dumps(metadata).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_version", ["v3", "v4"])
@pytest.mark.parametrize("new_entry_survives", [True, False])
async def test_new_old_new_handoff_matches_a_cold_intaris_replay(
    monkeypatch: pytest.MonkeyPatch, new_entry_survives: bool, old_version: str
) -> None:
    intaris = _Intaris()
    values: dict[str, bytes] = {}
    service = _redis(values, monkeypatch)
    expected = {
        "c1": [
            {
                "operation": "compact_result",
                "rendering_policy_version": 3,
                "parameters": {"recovery_kind": 2},
            }
        ],
        "event:6": [
            {
                "operation": "omit_prior_thinking",
                "rendering_policy_version": 1,
                "parameters": {"event_seq": 6},
            }
        ],
    }
    assert await _cold_decisions(intaris) == expected

    first_new = SessionCache(intaris, redis_service=service)
    await first_new.refresh(_session())
    new_key = f"cognis:session-cache:v5:{SESSION}"
    assert new_key in values

    # An old replica processes the next event, drops the decisions it does not
    # know and publishes its advanced watermark.
    intaris.events.append({"seq": 8, "type": "assistant_message", "data": {"content": "c"}})
    _old_replica_write(values, new_key, old_version)
    if not new_entry_survives:
        values.pop(new_key)

    second_new = SessionCache(intaris, redis_service=service)
    await second_new.refresh(_session())

    assert second_new.get_projection_decisions(SESSION) == expected
    assert second_new.get_projection_decisions(SESSION) == await _cold_decisions(intaris)


@pytest.mark.asyncio
async def test_invalidation_also_removes_the_old_replica_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values: dict[str, bytes] = {
        f"cognis:session-cache:v3:{SESSION}": b"{}",
        f"cognis:session-cache:v4:{SESSION}": b"{}",
    }
    cache = SessionCache(_Intaris(), redis_service=_redis(values, monkeypatch))
    await cache.refresh(_session())

    await cache._redis_delete(SESSION)  # noqa: SLF001

    assert values == {key: value for key, value in values.items() if ":chunk:" in key}
