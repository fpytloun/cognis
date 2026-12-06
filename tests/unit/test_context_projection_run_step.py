"""The context projection rule observed through ``AgentLoop.run_step``.

Each test drives a real turn: a fake model calls a tool on every cycle, the
fake tool returns a fixed-size output, and the recorded provider requests are
checked against the rule in ``docs/guide/context-management.md``.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from cognis.core.agent_loop import CHAT_POLICY, AgentLoop, PauseWaiter, SessionLock, StepContext
from cognis.core.compaction import CompactionResult
from cognis.core.context_budget import resolve_context_budget
from cognis.core.context_projection import ContextProjectionPolicy, tool_call_signature
from cognis.core.tool_exposure import LLMApiMode, ToolDiscoveryMode, ToolExposureContract
from cognis.core.tool_output_store import SavedToolOutput
from cognis.models.agent import AgentDefinition, AgentLLMConfig
from cognis.models.config import ModelInfo
from cognis.models.deliverable import Deliverable
from cognis.models.session import ReasoningReportResult
from cognis.models.tool import ToolResult
from cognis.models.workflow import StepDefinition
from cognis.providers.guardrails.errors import IntarisHTTPError
from cognis.providers.llm.message_projection import project_messages_for_provider
from tests.unit.test_agent_loop import (
    _FakeContextAssembler,
    _NoopEventBus,
    _NoopGuardrails,
    _NoopRememberQueue,
    _NoopSessionCache,
    _NoopSessionManager,
    _RecordingGuardrails,
    _SessionStub,
    _SuccessfulCompactionStrategy,
    _test_model_info,
)
from tests.unit.test_context_assembler import _IntarisHistory

LONG_TURN_WINDOW = 400_000
SMALL_WINDOW = 100_000
PLACEHOLDER = "Tool output omitted from prompt."


def _budget(window: int) -> int:
    return resolve_context_budget(
        max_context_tokens=window,
        max_input_tokens=0,
        agent_max_tokens=None,
        model_max_output_tokens=0,
    ).available_prompt_tokens


class _ToolLoopLLM:
    """Calls one uniquely named tool per cycle, then answers; tokens are characters."""

    def __init__(self, *, tool_cycles: int) -> None:
        self.tool_cycles = tool_cycles
        self.requests: list[list[dict[str, Any]]] = []
        self.request_kwargs: list[dict[str, Any]] = []
        self.prompt_tokens: list[int] = []
        # (messages, kwargs, number of turn requests sent before it)
        self.summary_requests: list[tuple[list[dict[str, Any]], dict[str, Any], int]] = []

    async def generate(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        self.summary_requests.append(
            ([dict(message) for message in messages], kwargs, len(self.requests))
        )
        return {"choices": [{"message": {"content": "compact summary"}}]}

    def count_tokens(self, text: object, model: str | None = None) -> int:
        del model
        return len(str(text))

    def count_messages_tokens(
        self, messages: list[dict[str, Any]], model: str | None = None
    ) -> int:
        del model
        total = 0
        for message in messages:
            content = message.get("content")
            total += len(content if isinstance(content, str) else json.dumps(content or ""))
            for call in message.get("tool_calls") or []:
                total += len(json.dumps(call, default=str))
        return total

    async def get_model_info(self, model: str | None, **_: object) -> SimpleNamespace:
        del model
        return _test_model_info()

    async def stream_generate(self, messages: list[dict[str, Any]], **kwargs: Any):
        self.requests.append([dict(message) for message in messages])
        self.request_kwargs.append(kwargs)
        # Same estimate the loop uses: messages plus the serialized tool schemas.
        schemas = kwargs.get("tools") or []
        self.prompt_tokens.append(
            self.count_messages_tokens(messages)
            + (len(json.dumps(schemas, sort_keys=True)) if schemas else 0)
        )
        cycle = len(self.requests)
        if cycle > self.tool_cycles:
            yield {"choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}]}
            return
        yield {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"call_{cycle}",
                                "function": {
                                    "name": "bash",
                                    "arguments": json.dumps({"command": f"step {cycle}"}),
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }


class _FixedOutputRouter:
    def __init__(self, size: int) -> None:
        self.size = size

    async def execute(self, *args: object, **kwargs: object) -> ToolResult:
        del args, kwargs
        output = "o" * self.size
        return ToolResult(
            output=output, metadata={"_raw_output": output, "original_size": len(output)}
        )


class _Assembler(_FakeContextAssembler):
    """Records persisted projection decisions instead of writing Intaris events."""

    def __init__(self, window: int, turn_start_projection: dict[str, Any] | None = None) -> None:
        super().__init__(max_context_tokens=window)
        self.persisted: list[dict[str, list[dict[str, Any]]]] = []
        self.turn_start_projection = turn_start_projection or {}

    async def assemble(self, **kwargs: object) -> SimpleNamespace:
        result = await super().assemble(**kwargs)
        for key, value in self.turn_start_projection.items():
            setattr(result, key, value)
        return result

    async def persist_projection_decisions(self, *, decisions: Any, **_: object) -> None:
        self.persisted.append(dict(decisions))


class _ToolOutputStore:
    ttl_seconds = 3600

    async def save(self, call_id: str, output: str, **_: object) -> SavedToolOutput:
        del output
        return SavedToolOutput(artifact_id=f"toolout_{call_id}", anchors=[])


async def _run_turn(
    *,
    window: int,
    tool_cycles: int,
    output_size: int,
    compaction: Any = None,
    turn_start_projection: dict[str, Any] | None = None,
    guardrails: Any = None,
    pending_deliverables: list[Deliverable] | None = None,
    tool_output_store: Any = None,
    on_tool_result: Any = None,
) -> tuple[_ToolLoopLLM, Any]:
    llm = _ToolLoopLLM(tool_cycles=tool_cycles)
    assembler = _Assembler(window, turn_start_projection)
    loop = AgentLoop(
        providers=SimpleNamespace(llm=llm, guardrails=guardrails or _NoopGuardrails()),
        session_manager=_NoopSessionManager(),
        session_cache=_NoopSessionCache(),
        context_assembler=assembler,
        compaction_strategy=compaction or SimpleNamespace(),
        tool_router=_FixedOutputRouter(output_size),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        tool_output_store=tool_output_store or _ToolOutputStore(),
        default_max_tool_calls_per_turn=1_000,
        default_max_llm_cycles_per_turn=1_000,
    )
    ctx = StepContext(
        step_definition=StepDefinition(name="direct", type="run", prompt=""),
        session=_SessionStub(
            session_id="sess-projection",
            intaris_session_id="sess-projection",
            mnemory_session_id=None,
            user_email="user@example.com",
            agent_id="agent-1",
        ),
        conversation=SimpleNamespace(
            conversation_id="conv-projection",
            title=None,
            title_source="unset",
            context=SimpleNamespace(type="web", ref=None, platform_data={}),
        ),
        agent=AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
        policy=CHAT_POLICY,
        user_message="Work through the repository.",
        user_attachments=[],
        system_initiated=False,
    )
    # As if an earlier tool call in this turn wrote a deliverable.
    ctx.pending_assistant_deliverables.extend(pending_deliverables or [])
    output = await loop.run_step(ctx, on_tool_result=on_tool_result)
    llm.persisted = assembler.persisted  # type: ignore[attr-defined]
    return llm, output


def _payload(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return project_messages_for_provider(messages, provider=None, llm_api="chat").messages


def _projection_logs(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        record.extra_data  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage() == "context projection applied"
    ]


@pytest.mark.asyncio
async def test_long_turn_projects_once_per_trigger_and_extends_the_prefix_in_between(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="cognis.core.agent_loop")
    budget = _budget(LONG_TURN_WINDOW)
    # 6,000-character results: about 30 results between the target and the trigger.
    llm, output = await _run_turn(window=LONG_TURN_WINDOW, tool_cycles=110, output_size=6_000)

    assert output is not None and output.error is None
    payloads = [_payload(request) for request in llm.requests]
    sizes = llm.prompt_tokens
    rewrites = [
        index
        for index in range(1, len(payloads))
        if payloads[index][: len(payloads[index - 1])] != payloads[index - 1]
    ]
    projections = _projection_logs(caplog)

    # Every prefix rewrite is one logged projection, and each projection is a single rewrite.
    assert len(projections) >= 2
    assert len(rewrites) == len(projections)
    # Projections are spaced by the growth from the target back to the trigger.
    assert all(
        later - earlier >= 10 for earlier, later in zip(rewrites, rewrites[1:], strict=False)
    )
    # A request never exceeds the prompt budget, and a projection lands at the target.
    assert max(sizes) <= budget
    for index in rewrites:
        assert sizes[index] <= 0.35 * budget
        assert sizes[index - 1] < 0.85 * budget
    # The ten newest results always stay verbatim.
    final_results = [m for m in llm.requests[-1] if m.get("role") == "tool"]
    assert all(PLACEHOLDER not in str(m["content"]) for m in final_results[-10:])
    assert any(PLACEHOLDER in str(m["content"]) for m in final_results[:-10])
    assert {projection["projection_phase"] for projection in projections} == {"within_turn"}
    # Each projection is persisted once, before the request that uses it.
    assert len(llm.persisted) == len(projections)  # type: ignore[attr-defined]
    assert not any(projection["emergency_compaction_required"] for projection in projections)


@pytest.mark.asyncio
async def test_an_exhausted_projection_compacts_once_instead_of_cutting_every_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """100k window, about 45k of tool schemas: protected results keep a projection above 72.5%."""

    caplog.set_level(logging.INFO, logger="cognis.core.agent_loop")
    compaction = _SuccessfulCompactionStrategy()
    budget = _budget(SMALL_WINDOW)

    # About 9k tokens per result: the three always-protected results plus the
    # schemas stay above the exhaustion point (three quarters of the way from
    # the 35% target to the 85% trigger).
    llm, output = await _run_turn(
        window=SMALL_WINDOW, tool_cycles=6, output_size=9_000, compaction=compaction
    )

    assert output is not None
    assert compaction.calls == ["tool_loop_pressure"]
    assert _projection_logs(caplog) == []
    assert max(llm.prompt_tokens) < 0.85 * budget
    # The summary is written by the request the turn was about to send: the last
    # delivered request byte for byte, the new tool exchange, then the instruction.
    assert compaction.summaries == ["compact summary"]
    ((summary_messages, summary_kwargs, sent_before),) = llm.summary_requests
    last_request = llm.requests[sent_before - 1]
    last_kwargs = llm.request_kwargs[sent_before - 1]
    assert summary_messages[: len(last_request)] == last_request
    assert [message["role"] for message in summary_messages[len(last_request) :]] == [
        "assistant",
        "tool",
        "user",
    ]
    assert "<context_compaction>" in summary_messages[-1]["content"]
    assert summary_kwargs["tools"] == last_kwargs["tools"]
    assert summary_kwargs["task_type"] == "compaction"
    # Nothing in the delivered prefix was projected again for the summary.
    assert not any(PLACEHOLDER in str(message.get("content")) for message in summary_messages)


class _FailedCompaction:
    """Nothing could be compacted: the turn must stop with its work preserved."""

    preserve_turns = 10

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def compact(self, session: object, *, trigger: str, **_: object) -> CompactionResult:
        del session
        self.calls.append(trigger)
        return CompactionResult(compacted=False, method="llm_failed")


@pytest.mark.asyncio
async def test_failed_compaction_after_tools_still_presents_the_turns_deliverables() -> None:
    """Regression: the failed pressure gate returned before the turn's epilogue."""

    compaction = _FailedCompaction()
    guardrails = _RecordingGuardrails()
    deliverable = Deliverable(deliverable_id="dlv-written", version=1, content="Report")

    _llm, output = await _run_turn(
        window=SMALL_WINDOW,
        tool_cycles=6,
        output_size=9_000,
        compaction=compaction,
        guardrails=guardrails,
        pending_deliverables=[deliverable],
    )

    assert compaction.calls == ["tool_loop_pressure"]
    assert output is not None and output.outcome is not None
    assert output.outcome.status == "failed"
    presented = [
        event.data.get("deliverable_id")
        for event in guardrails.recorded_events
        if event.data.get("event") == "assistant_deliverable"
    ]
    assert presented == ["dlv-written"]


@pytest.mark.asyncio
async def test_a_projection_below_the_exhaustion_point_buys_several_requests_without_compaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same window and schemas with 3k-token results: projecting is enough."""

    caplog.set_level(logging.INFO, logger="cognis.core.agent_loop")
    compaction = _SuccessfulCompactionStrategy()
    budget = _budget(SMALL_WINDOW)
    exhaustion_point = (0.35 + 0.75 * (0.85 - 0.35)) * budget

    llm, output = await _run_turn(
        window=SMALL_WINDOW, tool_cycles=18, output_size=3_000, compaction=compaction
    )

    assert output is not None
    assert compaction.calls == []
    projection_requests = [
        index
        for index, (before, after) in enumerate(
            zip(llm.prompt_tokens, llm.prompt_tokens[1:], strict=False)
        )
        if after < before
    ]
    projections = _projection_logs(caplog)
    assert len(projections) == len(projection_requests) >= 2
    assert all(projection["after_prompt_tokens"] <= exhaustion_point for projection in projections)
    # Each projection buys several requests before the next one.
    assert (
        min(b - a for a, b in zip(projection_requests, projection_requests[1:], strict=False)) >= 5
    )
    assert max(llm.prompt_tokens) < 0.85 * budget


@pytest.mark.asyncio
async def test_repeating_a_call_cleared_by_the_cold_turn_start_projection_is_measured(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="cognis.core.agent_loop")
    cleared = tool_call_signature("bash", {"command": "step 1"})

    await _run_turn(
        window=SMALL_WINDOW,
        tool_cycles=2,
        output_size=100,
        turn_start_projection={
            "context_projection_id": "projection_cold",
            "context_projection_phase": "cold_turn_start",
            "context_projection_call_ids": ["call_old"],
            "context_projection_call_signatures": [cleared],
        },
    )

    reused = [
        record.extra_data  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage() == "context projection evidence reused"
    ]
    # The first tool call repeats the cleared call; the second is new.
    assert [
        (item["projection_id"], item["projection_phase"], item["evidence_kind"]) for item in reused
    ] == [("projection_cold", "cold_turn_start", "re_read")]


class _UnderestimatingTokenizerLLM(_ToolLoopLLM):
    """An Anthropic-like model whose provider counts 1.56 tokens per estimated token.

    Production counts Claude prompts with cl100k_base; Opus 5.5 reports about
    1.56 times that. The loop's estimate here is characters, so the provider
    reports ceil(1.56 x (messages + serialized tool schemas)).
    """

    RATIO = 1.56

    def __init__(self) -> None:
        super().__init__(tool_cycles=0)
        self.answer = "Done."

    async def resolve_model_target(self, **_: object) -> tuple[str, str]:
        return "claude-test", "anthropic"

    async def get_model_info(self, model: str | None, **_: object) -> ModelInfo:  # type: ignore[override]
        del model
        return ModelInfo(
            model_id="claude-test",
            context_window=1_000_000,
            max_input_tokens=1_000_000,
            max_output_tokens=4_096,
            supported_cache_ttls=["5m", "1h"],
        )

    def _usage(self, messages: list[dict[str, Any]], kwargs: dict[str, Any]) -> dict[str, int]:
        schemas = kwargs.get("tools") or []
        estimate = self.count_messages_tokens(messages) + (
            len(json.dumps(schemas, sort_keys=True)) if schemas else 0
        )
        return {"prompt_tokens": math.ceil(estimate * self.RATIO), "completion_tokens": 2}

    async def stream_generate(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        self.requests.append([dict(message) for message in messages])
        yield {
            "choices": [{"delta": {"content": self.answer}, "finish_reason": "stop"}],
            "usage": self._usage(messages, kwargs),
        }


class _ToolOnlyFirstLLM(_UnderestimatingTokenizerLLM):
    """The first response only calls a tool; the closing text reports no usage."""

    async def stream_generate(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        if len(self.requests) == 0:
            self.requests.append([dict(message) for message in messages])
            call = {"index": 0, "id": "call_status", "function": {"name": "bash"}}
            call["function"]["arguments"] = json.dumps({"command": "status"})
            yield {
                "choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}],
                "usage": self._usage(messages, kwargs),
            }
            return
        if len(self.requests) == 1:
            self.requests.append([dict(message) for message in messages])
            yield {"choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}]}
            return
        async for chunk in super().stream_generate(messages, **kwargs):
            yield chunk


def _controller_tool_history(
    *, recoverable: int, unrecoverable: int, protect_unsaved: bool = False
) -> list[dict[str, Any]]:
    """Old evidence first; most results come from tools without a saved output.

    An unsaved result is still recoverable from its recorded event, so
    projection can clear it unless ``protect_unsaved`` protects it.
    """

    events: list[dict[str, Any]] = [
        {"type": "user_message", "data": {"content": "Coordinate the release."}}
    ]
    for index in range(recoverable + unrecoverable):
        call_id = f"call_history_{index}"
        saved = index < recoverable
        result: dict[str, Any] = {
            "call_id": call_id,
            "name": "read" if saved else "agent_conversation_get",
            "result": f"result {index} " + "x" * (3_000 if saved else 12_000),
        }
        if saved:
            result["recovery_call_id"] = call_id
        elif protect_unsaved:
            result["protect_from_pruning"] = True
        events.extend(
            [
                {
                    "type": "tool_call",
                    "data": {"call_id": call_id, "name": result["name"], "arguments": "{}"},
                },
                {"type": "tool_result", "data": result},
            ]
        )
    events.append({"type": "assistant_message", "data": {"content": "Waiting for the workers."}})
    return events


class _ReplicaIntaris(_IntarisHistory):
    """Durable Intaris log shared by every controller replica.

    Like the receiver (intaris/api/schemas.py ``SessionEvent``), it rejects an
    event whose data is longer than 1 MiB as compact, ASCII-escaped JSON.
    """

    async def report_reasoning(self, **_: object) -> ReasoningReportResult:
        return ReasoningReportResult(ok=True)

    async def record_events(self, **kwargs: object) -> object:
        for event in cast(list[Any], kwargs["events"]):
            if len(json.dumps(event.data, separators=(",", ":"))) > 1_048_576:
                request = httpx.Request("POST", "https://intaris.test/api/v1/session/s/events")
                response = httpx.Response(422, request=request)
                raise IntarisHTTPError(
                    httpx.HTTPStatusError("too large", request=request, response=response),
                    operation="record_events",
                )
        return await super().record_events(**kwargs)


async def _run_replica_turn(
    intaris: _ReplicaIntaris,
    llm: _UnderestimatingTokenizerLLM,
    *,
    turn_id: str,
    text: str,
    delegated_max_steps: int | None = None,
    workspace_root: str | None = None,
    executor: Any = None,
) -> tuple[Any, list[dict[str, Any]], list[str]]:
    """Run one direct turn on a freshly started replica: empty memory, no Redis.

    ``delegated_max_steps`` runs the turn as a delegated child with that step
    budget; 1 makes the first request text-only finalization. An explicit
    ``workspace_root`` with an ``executor`` loads its project instructions at
    the turn start.
    """

    from cognis.core.context import ContextAssembler
    from cognis.core.session_cache import SessionCache
    from tests.unit.test_context_assembler import _conversation, _Memory, _session, _SessionManager

    session = _session()
    if delegated_max_steps is not None:
        session = session.model_copy(update={"parent_session_id": "sess-parent"})
    cache = SessionCache(intaris)
    loop = AgentLoop(
        providers=SimpleNamespace(llm=llm, guardrails=intaris),
        session_manager=_NoopSessionManager(),
        session_cache=cache,
        context_assembler=ContextAssembler(
            memory=_Memory(),
            guardrails=intaris,
            llm=llm,
            session_cache=cache,
            session_manager=_SessionManager(),
        ),
        compaction_strategy=SimpleNamespace(preserve_turns=2),
        tool_router=_FixedOutputRouter(200),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        tool_output_store=_ToolOutputStore(),
    )
    compactions: list[str] = []

    async def record_compaction(*_: object, **kwargs: object) -> CompactionResult:
        compactions.append(str(kwargs.get("trigger")))
        return CompactionResult(compacted=False, method="noop")

    loop._auto_compact = record_compaction  # type: ignore[method-assign]
    frames: list[dict[str, Any]] = []

    async def on_context_usage(usage: dict[str, Any]) -> None:
        frames.append(dict(usage))

    output = await loop.run_step(
        StepContext(
            step_definition=StepDefinition(name="direct", type="run", prompt=""),
            session=session,
            conversation=_conversation(),
            agent=AgentDefinition(
                agent_id="agent-1",
                owner_email=session.user_email,
                name="Agent",
                system_prompt="You coordinate releases.",
                llm_config=AgentLLMConfig(model="claude-test", max_tokens=4_096),
                execution=(
                    {"steps": delegated_max_steps} if delegated_max_steps is not None else None
                ),
            ),
            policy=CHAT_POLICY,
            user_message=text,
            user_attachments=[],
            system_initiated=False,
            turn_id=turn_id,
            workspace_root=workspace_root,
            workspace_root_explicit=workspace_root is not None,
            executor_connection=executor,
        ),
        on_context_usage=on_context_usage,
    )
    await cache.aclose()
    return output, frames, compactions


def _tool_content(request: list[dict[str, Any]], call_id: str) -> str:
    return next(
        str(message.get("content"))
        for message in request
        if message.get("role") == "tool" and message.get("tool_call_id") == call_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("llm_type", "recorded_on"),
    [(_UnderestimatingTokenizerLLM, "assistant_message"), (_ToolOnlyFirstLLM, "tool_call")],
    ids=["text-response", "tool-only-response"],
)
async def test_after_a_restart_a_cold_turn_start_uses_the_recorded_calibration(
    llm_type: type[_UnderestimatingTokenizerLLM], recorded_on: str
) -> None:
    """Replays the incident of sess_db6b0408 at a smaller scale.

    The estimator undercounts the provider by a factor of 1.56. After a pod
    restart and more than an hour idle, neither replica memory nor Redis holds
    that calibration; the session history does. Most results have no saved
    output, so the cold projection clears little. Below the trigger it still
    only projects and sends: compaction stays the brake from the trigger up.
    """

    # The unsaved results are protected, so the cold projection can clear
    # only the two saved ones.
    intaris = _ReplicaIntaris(
        _controller_tool_history(recoverable=2, unrecoverable=37, protect_unsaved=True)
    )
    llm = llm_type()

    # First turn, warm: the provider reports the size of the full prompt once.
    _, warm_frames, warm_compactions = await _run_replica_turn(
        intaris, llm, turn_id="turn_warm", text="Status?"
    )
    warm_requests = len(llm.requests)
    assert warm_compactions == []
    recorded = [
        cast(dict[str, Any], event["data"])["prompt_token_calibration"]
        for event in intaris.events
        if event["type"] in {"assistant_message", "tool_call"}
        and "prompt_token_calibration" in cast(dict[str, Any], event["data"])
    ]
    assert [
        event["type"]
        for event in intaris.events
        if "prompt_token_calibration" in cast(dict[str, Any], event["data"])
    ] == [recorded_on]
    assert recorded[0]["observed_ratio"] == pytest.approx(1.56, abs=0.01)

    # Pods restart and the session idles for two hours: no replica memory,
    # Redis runtime metadata expired, only Intaris remains.
    two_hours_ago = datetime.fromtimestamp(time.time() - 7_200, UTC).isoformat()
    for event in intaris.events:
        event["ts"] = two_hours_ago

    output, frames, compactions = await _run_replica_turn(
        intaris, llm, turn_id="turn_cold", text="Continue."
    )

    policy = ContextProjectionPolicy.from_budget(frames[0]["available_prompt_tokens"])
    measured = frames[0]
    # The calibration came from the durable record of the previous turn.
    assert (
        measured["prompt_token_calibration"]["source_request_id"]
        == recorded[0]["source_request_id"]
    )
    assert measured["prompt_tokens"] == math.ceil(
        measured["raw_prompt_tokens"] * recorded[0]["applied_ratio"]
    )
    # Calibrated, the prompt is above the turn-start exhaustion point but below
    # the trigger, as in the incident (about 629k against 587k and 713k).
    assert policy.exhaustion_tokens("cold_turn_start") < measured["prompt_tokens"]
    assert measured["prompt_tokens"] < policy.trigger_tokens
    # The cold projection cleared what it could, then the request was sent.
    assert len(llm.requests) == warm_requests + 1
    cold_request = llm.requests[-1]
    assert PLACEHOLDER in _tool_content(cold_request, "call_history_0")
    assert "x" * 12_000 in _tool_content(cold_request, "call_history_2")
    assert compactions == []
    assert output is not None and output.error is None
    # Every usage frame carries the projection thresholds.
    assert all(frame["context_projection_policy"] for frame in [*warm_frames, *frames])


class _FallbackServedLLM(_UnderestimatingTokenizerLLM):
    """The primary target fails over to ``target`` before any output.

    ``claude-fallback`` shares the estimator identity but counts twice the
    primary's tokens for the same text; ``claude-uncounted`` has no local
    estimator. The serving provider reports 1.56 times the fallback count of
    exactly the request it received: its messages and the tools it was given.
    """

    inference_recovery = SimpleNamespace()

    def __init__(self, target: tuple[str, str] = ("claude-fallback", "anthropic-fallback")) -> None:
        super().__init__()
        self.target = target

    @staticmethod
    def _scale(model: str | None) -> int:
        if model == "claude-uncounted":
            raise NotImplementedError("no local tokenizer")
        return 2 if model == "claude-fallback" else 1

    def count_tokens(self, text: object, model: str | None = None) -> int:
        return len(str(text)) * self._scale(model)

    def count_messages_tokens(
        self, messages: list[dict[str, Any]], model: str | None = None
    ) -> int:
        return super().count_messages_tokens(messages) * self._scale(model)

    def token_estimator_identity(self, model: str) -> str:
        del model
        return "fake-estimator:v1"

    async def get_model_info(self, model: str | None, **_: object) -> ModelInfo:  # type: ignore[override]
        info = await super().get_model_info(model)
        return info.model_copy(update={"model_id": model or "claude-test"})

    async def resolve_tool_exposure_contract(self, **_: object) -> ToolExposureContract:
        return ToolExposureContract(
            llm_api=LLMApiMode.CHAT_COMPLETIONS, discovery_mode=ToolDiscoveryMode.NONE
        )

    async def stream_generate(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        model, provider_id = self.target
        prepared = await kwargs["cognis_prepare_candidate"](
            SimpleNamespace(target=SimpleNamespace(model=model, provider_id=provider_id))
        )
        yield {"_inference_selection": {"decoder": prepared.decoder}}
        sent, tools = prepared.messages, prepared.kwargs.get("tools") or []
        self.requests.append([dict(message) for message in sent])
        count_model = "claude-test" if model == "claude-uncounted" else model
        estimate = self.count_messages_tokens(sent, count_model) + (
            self.count_tokens(json.dumps(tools, sort_keys=True), count_model) if tools else 0
        )
        yield {
            "choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": math.ceil(estimate * self.RATIO), "completion_tokens": 2},
        }


class _NativeAccountFailoverLLM(_FallbackServedLLM):
    """A native Anthropic chain that fails over to another account of the same model."""

    def __init__(self) -> None:
        super().__init__(target=("claude-test", "anthropic-backup"))

    async def prepare_anthropic_native_chain(self, **kwargs: Any) -> dict[str, Any]:
        from cognis.providers.llm.anthropic.integration import (
            NATIVE_REQUEST_CONTEXT_KWARG,
            NATIVE_TOOL_BUNDLE_KWARG,
            build_native_chain,
        )
        from tests.unit.test_native_account_replay import provider

        context, bundle = build_native_chain(
            provider=provider(kwargs["provider_id"]),
            model=kwargs["model"],
            model_info=kwargs["model_info"],
            exposed_tools=kwargs["tools"],
            alias_map=kwargs["alias_map"],
            stable_id_map=kwargs["stable_id_map"],
            argument_alias_map=kwargs["argument_alias_map"],
            thinking=kwargs["thinking"],
            credential_ref="$credential:anthropic-oauth",
        )
        return {
            NATIVE_REQUEST_CONTEXT_KWARG: context.to_dict(),
            NATIVE_TOOL_BUNDLE_KWARG: bundle.to_dict(),
        }


def _native_history() -> list[dict[str, Any]]:
    """Earlier native Anthropic answer, replayed with its envelope."""

    from cognis.providers.llm.anthropic.contracts import AnthropicNativeEnvelope
    from cognis.providers.llm.anthropic.integration import (
        NATIVE_REQUEST_CONTEXT_KWARG,
        NATIVE_TOOL_BUNDLE_KWARG,
    )
    from tests.unit.test_native_account_replay import chain

    source, _ = chain("anthropic", model="claude-test")
    context = source[NATIVE_REQUEST_CONTEXT_KWARG]
    envelope = AnthropicNativeEnvelope(
        native_blocks=({"type": "text", "text": "Earlier answer."},),
        stop_reason="end_turn",
        stop_details={},
        usage={},
        pending_client_message_id=None,
        pending_server_message_id=None,
        bundle_fingerprint=source[NATIVE_TOOL_BUNDLE_KWARG]["fingerprint"],
        provider_fingerprint=context["chain_id"],
        model_fingerprint=context["model"],
        thinking_fingerprint=context["thinking_fingerprint"],
    ).to_dict()
    return [
        {"type": "user_message", "data": {"content": "Coordinate the release."}},
        {
            "type": "assistant_message",
            "data": {"content": "Earlier answer.", "anthropic_native_envelope": envelope},
        },
    ]


class _FlakyAnswerIntaris(_ReplicaIntaris):
    """Answers the first append of a large answer with a transient 503."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        super().__init__(events)
        self.answer_attempts: list[tuple[dict[str, Any], str]] = []

    async def health(self) -> Any:
        return SimpleNamespace(status="healthy")

    async def record_events(self, **kwargs: object) -> object:
        events = cast(list[Any], kwargs["events"])
        answers = [
            event
            for event in events
            if event.type == "assistant_message" and len(str(event.data.get("content"))) > 100_000
        ]
        if answers:
            self.answer_attempts.append(
                (json.loads(json.dumps(answers[0].data)), str(kwargs.get("idempotency_key")))
            )
            if len(self.answer_attempts) == 1:
                request = httpx.Request("POST", "https://intaris.test/api/v1/session/s/events")
                response = httpx.Response(503, request=request)
                raise IntarisHTTPError(
                    httpx.HTTPStatusError("unavailable", request=request, response=response),
                    operation="record_events",
                )
        return await super().record_events(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("transient_failure", [False, True], ids=["first-try", "after-503"])
async def test_a_response_near_the_intaris_event_limit_is_recorded_without_calibration(
    transient_failure: bool,
) -> None:
    """Calibration is optional: it never makes a streamed answer unrecordable.

    The answer is multibyte text, which Intaris counts with its ASCII escapes
    (\\u00e9 is six characters), so its UTF-8 size is far below the limit. A
    retried append sends the same stripped data under the same idempotency key.
    """

    limit = 1_048_576
    history = _controller_tool_history(recoverable=1, unrecoverable=1)
    intaris = _FlakyAnswerIntaris(history) if transient_failure else _ReplicaIntaris(history)
    llm = _UnderestimatingTokenizerLLM()
    llm.answer = "é" * 1_000
    await _run_replica_turn(intaris, llm, turn_id="turn_small", text="Status?")
    small = dict(cast(dict[str, Any], intaris.events[-1]["data"]))
    assert small["content"] == llm.answer and "prompt_token_calibration" in small
    calibration_chars = len(
        json.dumps({"prompt_token_calibration": small.pop("prompt_token_calibration")})
    )
    frame_chars = len(json.dumps(small, separators=(",", ":"))) - 6 * 1_000

    # The same event with an answer 100 characters short of the limit: it fits
    # alone, but not with the calibration.
    llm.answer = "é" * ((limit - frame_chars - 100) // 6)
    assert len(llm.answer.encode()) < limit // 2
    assert frame_chars + 6 * len(llm.answer) + calibration_chars > limit

    output, _, _ = await _run_replica_turn(intaris, llm, turn_id="turn_large", text="More?")

    assert output is not None and output.error is None
    large = cast(dict[str, Any], intaris.events[-1]["data"])
    assert intaris.events[-1]["type"] == "assistant_message"
    assert large["content"] == llm.answer
    assert "prompt_token_calibration" not in large
    if isinstance(intaris, _FlakyAnswerIntaris):
        (first_data, first_key), (retry_data, retry_key) = intaris.answer_attempts
        assert retry_key == first_key
        assert retry_data == first_data
        assert "prompt_token_calibration" not in first_data


def _recorded_calibrations(intaris: _ReplicaIntaris) -> list[dict[str, Any]]:
    return [
        cast(dict[str, Any], event["data"])["prompt_token_calibration"]
        for event in intaris.events
        if event["type"] in {"assistant_message", "tool_call"}
        and "prompt_token_calibration" in cast(dict[str, Any], event["data"])
    ]


@pytest.mark.asyncio
async def test_a_fallback_response_is_calibrated_against_the_request_it_received() -> None:
    intaris = _ReplicaIntaris(_controller_tool_history(recoverable=1, unrecoverable=1))
    llm = _FallbackServedLLM()

    output, _, _ = await _run_replica_turn(intaris, llm, turn_id="turn_fallback", text="Status?")

    assert output is not None and output.error is None
    recorded = _recorded_calibrations(intaris)
    assert len(recorded) == 1
    assert (recorded[0]["provider_id"], recorded[0]["model"]) == (
        "anthropic-fallback",
        "claude-fallback",
    )
    # Divided by the primary's estimate it would read about 3.1.
    assert recorded[0]["observed_ratio"] == pytest.approx(1.56, abs=0.01)


@pytest.mark.asyncio
async def test_a_fallback_without_a_local_estimator_still_serves_the_turn() -> None:
    intaris = _ReplicaIntaris(_controller_tool_history(recoverable=1, unrecoverable=1))
    llm = _FallbackServedLLM(target=("claude-uncounted", "other-provider"))

    output, _, _ = await _run_replica_turn(intaris, llm, turn_id="turn_fallback", text="Status?")

    assert output is not None and output.error is None
    assert len(llm.requests) == 1
    assert [
        event["data"]["content"] for event in intaris.events if event["type"] == "assistant_message"
    ][-1] == "Done."
    # Nothing to divide the usage by: the response stays uncalibrated.
    assert _recorded_calibrations(intaris) == []


@pytest.mark.asyncio
async def test_a_saturated_cpu_offload_queue_does_not_block_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The optional prompt count finds the CPU offload queue full; the backup still answers."""

    import cognis.core.agent_loop as agent_loop
    from cognis.core.cpu_offload import CpuOffloadSaturated

    run_cpu_bound = agent_loop.run_cpu_bound

    async def saturated_for_prompt_counts(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        if getattr(fn, "__func__", None) is AgentLoop._raw_prompt_token_estimate:
            raise CpuOffloadSaturated("cpu offload queue is full (16 admitted)")
        return await run_cpu_bound(fn, *args, **kwargs)

    monkeypatch.setattr(agent_loop, "run_cpu_bound", saturated_for_prompt_counts)
    intaris = _ReplicaIntaris(_controller_tool_history(recoverable=1, unrecoverable=1))
    llm = _FallbackServedLLM()

    output, _, _ = await _run_replica_turn(intaris, llm, turn_id="turn_busy", text="Status?")

    assert output is not None and output.error is None
    assert len(llm.requests) == 1
    assert [
        event["data"]["content"] for event in intaris.events if event["type"] == "assistant_message"
    ][-1] == "Done."
    # The backup's request could not be counted: it stays uncalibrated.
    assert _recorded_calibrations(intaris) == []


class _FailingEstimatorFallbackLLM(_FallbackServedLLM):
    """The backup's estimator fails and echoes the text it last counted."""

    def __init__(self) -> None:
        super().__init__()
        self.last_counted = ""

    def count_messages_tokens(
        self, messages: list[dict[str, Any]], model: str | None = None
    ) -> int:
        self.last_counted = json.dumps(messages)[-300:]
        return super().count_messages_tokens(messages, model)

    def token_estimator_identity(self, model: str) -> str:
        if model == "claude-fallback":
            raise ValueError(f"cannot identify estimator for {self.last_counted}")
        return super().token_estimator_identity(model)


@pytest.mark.asyncio
async def test_a_failing_estimator_neither_blocks_failover_nor_logs_prompt_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    intaris = _ReplicaIntaris(_controller_tool_history(recoverable=1, unrecoverable=1))
    llm = _FailingEstimatorFallbackLLM()
    secret = "do-not-log-this-request-text"

    with caplog.at_level(logging.DEBUG):
        output, _, _ = await _run_replica_turn(intaris, llm, turn_id="turn_bug", text=secret)

    assert output is not None and output.error is None
    assert [
        event["data"]["content"] for event in intaris.events if event["type"] == "assistant_message"
    ][-1] == "Done."
    assert _recorded_calibrations(intaris) == []
    failures = [
        r for r in caplog.records if r.getMessage() == "agent: prompt token estimate failed"
    ]
    assert [(r.levelno, r.extra_data["error_type"]) for r in failures] == [  # type: ignore[attr-defined]
        (logging.WARNING, "ValueError")
    ]
    assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delegated_max_steps", "calibrated"),
    [(None, True), (1, False)],
    ids=["regular-request", "text-only-finalization"],
)
async def test_a_native_account_failover_is_calibrated_only_when_its_request_is_known(
    delegated_max_steps: int | None, calibrated: bool
) -> None:
    """The backup account receives the frozen tool bundle with the replayed history.

    In text-only finalization the native transport decides whether that bundle
    is sent, so no estimate matches the request and nothing is recorded.
    """

    intaris = _ReplicaIntaris(_native_history())
    llm = _NativeAccountFailoverLLM()

    output, _, _ = await _run_replica_turn(
        intaris,
        llm,
        turn_id="turn_native",
        text="Status?",
        delegated_max_steps=delegated_max_steps,
    )

    assert output is not None and output.error is None
    recorded = _recorded_calibrations(intaris)
    if not calibrated:
        assert recorded == []
        return
    assert len(recorded) == 1
    assert recorded[0]["provider_id"] == "anthropic-backup"
    assert recorded[0]["observed_ratio"] == pytest.approx(1.56, abs=0.01)


@pytest.mark.asyncio
async def test_a_large_result_is_truncated_at_ingestion_relative_to_the_budget() -> None:
    # 5% of the 96,000-token budget at 4 characters per token.
    cap = 19_200

    llm, _ = await _run_turn(window=SMALL_WINDOW, tool_cycles=1, output_size=30_000)

    result = next(m for m in llm.requests[-1] if m.get("role") == "tool")
    assert len(result["content"]) <= cap
    assert "read_tool_output(call_id='call_1'" in result["content"]


@pytest.mark.asyncio
async def test_a_saved_output_is_one_artifact_read_tool_output_pages_back(tmp_path: Any) -> None:
    from cognis.tools.builtin.tool_output import handle_tool_output_tool
    from tests.unit.conftest import add_tool_output_conversation, make_tool_output_store

    store = await make_tool_output_store(tmp_path)
    await add_tool_output_conversation(
        store._session_factory, "conv-projection", "user@example.com"
    )
    results: list[dict[str, Any]] = []

    async def on_tool_result(*args: Any, **kwargs: Any) -> None:
        del kwargs
        results.append({"call_id": args[0], "presentation": args[8]})

    llm, _ = await _run_turn(
        window=SMALL_WINDOW,
        tool_cycles=1,
        output_size=30_000,
        tool_output_store=store,
        on_tool_result=on_tool_result,
    )

    [presented] = results
    artifact_id = presented["presentation"]["tool_output_artifact_id"]
    assert artifact_id.startswith("toolout_")
    assert presented["presentation"]["has_full_output"] is True
    visible = next(m for m in llm.requests[-1] if m.get("role") == "tool")
    assert len(visible["content"]) < 30_000
    page = await handle_tool_output_tool(
        "read_tool_output",
        {"call_id": "call_1", "limit": 5},
        store,
        conversation_id="conv-projection",
    )
    assert not page.is_error
    assert "1: " + "o" * 100 in page.output
    assert await store.fetch("call_1", conversation_id="conv-projection") == "o" * 30_000
    objects = [
        path
        for path in (tmp_path / "artifacts").rglob("*")
        if path.is_file() and path.name != ".metadata.json"
    ]
    assert [path.parent.name for path in objects] == [artifact_id]
