"""read_tool_output recovers no-copy results and arguments from the current session."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from cognis.core import historical_tool_output as ht
from cognis.core.agent_registry import AgentRegistry
from cognis.core.session_cache import SessionCache
from cognis.core.tool_router import ToolRouter
from cognis.models.agent import AgentDefinition, AgentPermissions
from cognis.models.session import SessionModel
from cognis.models.tool import Permission, ToolCall, ToolResult
from cognis.tools.builtin.tool_output import tool_output_tools
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_conversation_tools import _async_value, _SessionContext

OWNER = "alice@example.com"
CONVERSATION = "conv-1"
SESSION = "sess-1"
LONG_BRIEF = "Implement the projection plan. " * 400
# 40 lines of 2,400 three-byte characters: 96,039 characters, 288,039 bytes.
DENSE = "\n".join(chr(0x4E00 + index) * 2_400 for index in range(40))
# Literal closing tags grow when the router neutralizes them: 30 lines of 40
# tags, then one line of 1,500 tags that continues by column.
TAGS = "\n".join(["</tool_result>" * 40] * 30 + ["</tool_result>" * 1_500])
# Closing tags padded with whitespace shrink when neutralized: about 98,000
# raw characters per 7,600 delivered ones, so a page sized only as delivered
# would exceed the router's 50,000-character raw cap.
SPACED_TAGS = "\n".join([("</" + " " * 200 + "tool_result>") * 300] * 3)


class _Intaris:
    """Intaris-shaped event reader with a permissive guardrail decision."""

    def __init__(self, events: list[dict]) -> None:
        self.events = events

    async def read_events(self, session_id=None, *, after_seq=0, seqs=None, types=None, **_kw):
        selected = [
            event
            for event in self.events
            if event["seq"] > after_seq
            and (seqs is None or event["seq"] in seqs)
            and (types is None or event["type"] in types)
        ]
        return SimpleNamespace(events=selected, last_seq=len(self.events), has_more=False)


def _events() -> list[dict]:
    native_input = {"agent_id": "system:implement", "task": LONG_BRIEF}
    return [
        {"seq": 1, "type": "user_message", "data": {"content": "start"}},
        {
            "seq": 2,
            "type": "assistant_message",
            "data": {
                "content": "",
                "anthropic_native_envelope": {
                    "native_blocks": [
                        {
                            "type": "tool_use",
                            "id": "call-delegate",
                            "name": "delegate",
                            "input": native_input,
                        },
                    ]
                },
            },
        },
        {
            "seq": 3,
            "type": "tool_call",
            "data": {
                "call_id": "call-delegate",
                "name": "delegate",
                "arguments": {"agent_id": "system:implement", "task": LONG_BRIEF[:4000]},
            },
        },
        {
            "seq": 4,
            "type": "tool_call",
            "data": {
                "call_id": "call-status",
                "name": "agent_conversation_get",
                "arguments": {"conversation_id": "conv-child"},
            },
        },
        {
            "seq": 5,
            "type": "tool_result",
            "data": {
                "call_id": "call-status",
                "name": "agent_conversation_get",
                "result": "status: running\nturn: 3",
                "has_full_output": False,
            },
        },
        {
            "seq": 6,
            "type": "tool_call",
            "data": {"call_id": "call-legacy", "name": "describe_tool", "arguments": {}},
        },
        {
            "seq": 7,
            "type": "tool_result",
            "data": {"call_id": "call-legacy", "name": "describe_tool", "output": "legacy\ntext"},
        },
        {
            "seq": 8,
            "type": "tool_call",
            "data": {"call_id": "call-dense", "name": "get_subsession", "arguments": {}},
        },
        {
            "seq": 9,
            "type": "tool_result",
            "data": {"call_id": "call-dense", "name": "get_subsession", "result": DENSE},
        },
        {
            "seq": 10,
            "type": "tool_call",
            "data": {"call_id": "call-tags", "name": "get_subsession", "arguments": {}},
        },
        {
            "seq": 11,
            "type": "tool_result",
            "data": {"call_id": "call-tags", "name": "get_subsession", "result": TAGS},
        },
        {
            "seq": 12,
            "type": "tool_call",
            "data": {"call_id": "call-spaced", "name": "get_subsession", "arguments": {}},
        },
        {
            "seq": 13,
            "type": "tool_result",
            "data": {"call_id": "call-spaced", "name": "get_subsession", "result": SPACED_TAGS},
        },
        {
            "seq": 14,
            "type": "tool_call",
            "data": {"call_id": "call-dense-line", "name": "get_subsession", "arguments": {}},
        },
        {
            "seq": 15,
            "type": "tool_result",
            "data": {
                "call_id": "call-dense-line",
                "name": "get_subsession",
                "result": "\u4e00" * 20_000,
            },
        },
    ]


@pytest.fixture
def router(monkeypatch):
    conversation = SimpleNamespace(conversation_id=CONVERSATION, user_email=OWNER, status="active")
    row = SimpleNamespace(
        session_id=SESSION,
        intaris_session_id=SESSION,
        user_email=OWNER,
        conversation_id=CONVERSATION,
        agent_id="agent-1",
    )
    monkeypatch.setattr(ht, "get_conversation", lambda *args: _async_value(conversation))
    monkeypatch.setattr(ht, "get_session_row", lambda *args: _async_value(row))
    monkeypatch.setattr(
        AgentRegistry, "get", AsyncMock(return_value=SimpleNamespace(owner_email=OWNER))
    )
    return conversation, row


async def _read(arguments: dict, *, user_email: str = OWNER) -> str:
    return (await _execute(arguments, user_email=user_email)).output


def _next_cursor(output: str) -> tuple[int, int] | None:
    """Parse the page's continuation hint into ``(offset, column)``."""

    hints = [line for line in output.splitlines() if line.startswith("[")]
    hint = hints[-1] if hints else ""
    if "offset=" not in hint:
        return None
    return (
        int(hint.split("offset=")[1].split(",")[0]),
        int(hint.split("column=")[1].rstrip(".]")),
    )


async def _execute(
    arguments: dict,
    *,
    user_email: str = OWNER,
    tool_name: str = "read_tool_output",
    store: Any = None,
    llm: Any = None,
) -> ToolResult:
    intaris = _Intaris(_events())
    session = SessionModel(
        session_id=SESSION,
        intaris_session_id=SESSION,
        conversation_id=CONVERSATION,
        user_email=user_email,
        agent_id="agent-1",
    )
    cache = SessionCache(intaris)
    await cache.refresh(session)
    tool_router = ToolRouter(
        guardrails=intaris,
        session_factory=lambda: _SessionContext(),
        session_cache=cache,
        tool_output_store=store,
        llm=llm,
    )
    registry = ToolRegistry()
    for definition in tool_output_tools():
        registry.register(RegisteredTool(definition=definition))
    agent = AgentDefinition(
        agent_id="agent-1",
        owner_email=user_email,
        name="Agent",
        tools={},
        permissions=AgentPermissions(tool_permissions={"*": Permission.ALLOW}),
    )
    call = ToolCall(
        call_id="recover",
        name=tool_name,
        arguments=arguments,
        runtime_metadata={"resolved_model": "test-model"} if llm is not None else {},
    )
    return await tool_router.execute(call, session, agent, registry, executor=None)


class _ByteTokenizer:
    """Counts one token per UTF-8 byte, the most a byte-level BPE can need."""

    def count_tokens(self, text: str, model: str) -> int:
        return len(text.encode("utf-8"))


@pytest.mark.asyncio
async def test_a_maximal_dense_page_is_not_truncated_by_the_router_token_limit(router) -> None:
    # One line of three-byte characters is split by column right at the
    # 12,000-byte page budget.
    result = await _execute({"call_id": "call-dense-line", "limit": 2000}, llm=_ByteTokenizer())

    assert not result.is_error
    assert not result.metadata["truncated"]
    # Close to the 12,000-byte page budget (less the reserved room for an
    # injection alert), so the 12,500-token limit was live.
    assert len(result.output.encode("utf-8")) > 11_500
    offset, column = _next_cursor(result.output) or (0, 0)
    assert offset == 1 and 3_750 < column < 4_000


@pytest.mark.asyncio
async def test_no_copy_result_is_recovered_from_the_recorded_event(router) -> None:
    output = await _read({"call_id": "call-status"})

    assert "1: status: running" in output
    assert "2: turn: 3" in output


@pytest.mark.asyncio
async def test_dense_recorded_result_pages_reach_the_model_whole(router) -> None:
    from cognis.core.context_projection import TOOL_RESULT_INGESTION_MIN_CHARS
    from cognis.core.truncation import middle_truncate

    recovered: list[str] = []
    cursor: tuple[int, int] | None = (1, 0)
    while cursor is not None:
        output = await _read(
            {"call_id": "call-dense", "offset": cursor[0], "column": cursor[1], "limit": 2000}
        )
        # The smallest ingestion cap and the router's 12,500-token cap
        # (at most one token per UTF-8 byte) leave every page untouched.
        delivered, clipped = middle_truncate(output, TOOL_RESULT_INGESTION_MIN_CHARS)
        assert not clipped and len(delivered.encode("utf-8")) <= 12_500
        recovered.extend(
            line.split(": ", 1)[1]
            for line in delivered.splitlines()
            if line.split(": ", 1)[0].isdigit()
        )
        cursor = _next_cursor(delivered)

    # Exact text up to line endings; DENSE uses "\n" and has no trailing newline.
    assert "\n".join(recovered) == DENSE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call_id", "original"),
    [("call-tags", TAGS), ("call-spaced", SPACED_TAGS)],
    ids=["tags-grow", "tags-shrink"],
)
async def test_pages_of_closing_tags_settle_whole_at_the_smallest_ingestion_cap(
    router, call_id: str, original: str
) -> None:
    from cognis.core.agent_loop import (
        CHAT_POLICY,
        AgentLoop,
        ContextPressureSnapshot,
        PauseWaiter,
        SessionLock,
        StepContext,
    )
    from cognis.models.workflow import StepDefinition
    from tests.unit.test_agent_loop import (
        _FakeContextAssembler,
        _NoopEventBus,
        _NoopGuardrails,
        _NoopRememberQueue,
        _NoopSessionCache,
        _NoopSessionManager,
    )

    loop = AgentLoop(
        providers=SimpleNamespace(llm=SimpleNamespace(), guardrails=_NoopGuardrails()),
        session_manager=_NoopSessionManager(),
        session_cache=_NoopSessionCache(),
        context_assembler=_FakeContextAssembler(),
        compaction_strategy=SimpleNamespace(),
        tool_router=SimpleNamespace(artifact_store=None),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        tool_output_store=None,
    )
    # A 10,000-token prompt budget: the ingestion cap is its 8,000-character floor.
    ctx = StepContext(
        step_definition=StepDefinition(name="direct", type="run", prompt=""),
        session=SessionModel(
            session_id=SESSION,
            intaris_session_id=SESSION,
            conversation_id=CONVERSATION,
            user_email=OWNER,
            agent_id="agent-1",
        ),
        conversation=SimpleNamespace(conversation_id=CONVERSATION),
        agent=AgentDefinition(agent_id="agent-1", owner_email=OWNER, name="Agent"),
        policy=CHAT_POLICY,
        last_projection_snapshot=ContextPressureSnapshot(
            prompt_tokens=1_000,
            max_context_tokens=20_000,
            max_input_tokens=20_000,
            reserve_output_tokens=4_000,
            effective_reserve_output_tokens=4_000,
            available_prompt_tokens=10_000,
            threshold_prompt_tokens=8_500,
            exceeded=False,
            reason="test",
        ),
    )

    pieces: dict[int, str] = {}
    offset, column, pages = 1, 0, 0
    while True:
        arguments = {"call_id": call_id, "offset": offset, "column": column, "limit": 2000}
        result = await _execute(arguments)
        # The router's raw caps (50,000 characters, 12,500 tokens) did not clip it.
        assert not result.metadata["truncated"]
        messages: list[dict] = []
        await loop._finalize_regular_tool_result(
            ctx,
            tc=ToolCall(call_id=f"recover-{pages}", name="read_tool_output", arguments=arguments),
            tool_id="builtin:read_tool_output",
            result=result,
            events_to_record=[],
            messages=messages,
            collected_attachments=[],
            pending_assistant_attachments=[],
            promoted_tool_ids=set(),
            activated_tool_ids=set(),
            on_token=None,
            on_tool_result=None,
        )
        delivered = str(messages[-1]["content"])
        assert delivered == result.output
        pages += 1
        for line in delivered.splitlines():
            number, _, text = line.partition(": ")
            if number.isdigit():
                pieces[int(number)] = pieces.get(int(number), "") + text
        cursor = _next_cursor(delivered)
        if cursor is None:
            break
        offset, column = cursor

    # Every tag arrives and nothing is skipped. Whole tags arrive neutralized;
    # a column split can cut one between pages, so compare both neutralized.
    def neutralized(text: str) -> str:
        return re.sub(r"</\s*tool_result\s*>", "<\u200b/tool_result>", text)

    recovered = "\n".join(pieces[number] for number in sorted(pieces))
    assert neutralized(recovered) == neutralized(original)
    assert pages > 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("read_tool_output", {"call_id": "call-status", "column": -1}),
        ("read_tool_output", {"call_id": "call-status", "column": 1.5}),
        ("read_tool_output", {"call_id": "call-status", "column": True}),
        ("read_tool_output", {"call_id": "call-status", "column": "3"}),
        ("read_tool_output", {"call_id": "call-status", "offset": -1}),
        ("read_tool_output", {"call_id": "call-status", "offset": 0}),
        ("read_tool_output", {"call_id": "call-status", "offset": 1.5}),
        ("read_tool_output", {"call_id": "call-status", "offset": False}),
        ("read_tool_output", {"call_id": "call-status", "offset": "2"}),
        ("read_tool_output", {"call_id": "call-status", "limit": 0}),
        ("read_tool_output", {"call_id": "call-status", "limit": "10"}),
        ("read_tool_output", {"call_id": "call-status", "part": "everything"}),
        ("search_tool_output", {"call_id": "call-status", "pattern": "x", "context_lines": -1}),
        (
            "read_tool_output_anchor",
            {"call_id": "call-status", "anchor": "result:1", "before_lines": -5},
        ),
        (
            "read_tool_output_anchor",
            {"call_id": "call-status", "anchor": "result:1", "before_lines": "2"},
        ),
    ],
)
async def test_invalid_paging_arguments_are_rejected_before_reading(
    router, tool_name: str, arguments: dict
) -> None:
    result = await _execute(arguments, tool_name=tool_name)

    assert result.is_error
    assert result.metadata["code"] == "invalid_tool_arguments"
    assert "status: running" not in result.output


@pytest.mark.asyncio
async def test_an_integral_float_offset_is_accepted(router) -> None:
    # JSON Schema counts 2.0 as an integer.
    output = await _read({"call_id": "call-status", "offset": 2.0})

    assert "2: turn: 3" in output
    assert "1: status" not in output


@pytest.mark.asyncio
async def test_a_legacy_output_only_result_is_recovered(router) -> None:
    output = await _read({"call_id": "call-legacy"})

    assert "1: legacy\n2: text" in output


@pytest.mark.asyncio
async def test_exact_arguments_have_the_original_values(router) -> None:
    # The brief is one JSON line longer than a page: it continues by column.
    pieces: dict[int, str] = {}
    offset, column = 1, 0
    while True:
        output = await _read(
            {"call_id": "call-delegate", "part": "arguments", "offset": offset, "column": column}
        )
        for line in output.splitlines():
            number, _, text = line.partition(": ")
            if number.isdigit():
                pieces[int(number)] = pieces.get(int(number), "") + text
        cursor = _next_cursor(output)
        if cursor is None:
            break
        offset, column = cursor
    body = "\n".join(pieces[number] for number in sorted(pieces))
    # Exact values, not exact provider bytes: the JSON is shown indented.
    assert json.loads(body) == {"agent_id": "system:implement", "task": LONG_BRIEF}


@pytest.mark.asyncio
async def test_an_event_page_continues_on_the_event_on_a_replica_with_a_saved_copy(
    router,
) -> None:
    # Page 1 is served from the recorded event by a replica without a saved copy.
    first = await _read({"call_id": "call-dense", "limit": 2000})
    cursor = _next_cursor(first)
    assert cursor is not None

    # Page 2 lands on a replica that has a saved copy with other line breaks.
    saved = SimpleNamespace(
        content="1: saved copy", offset=1, limit=2000, total_lines=1, has_more=False
    )
    store = SimpleNamespace(read=AsyncMock(return_value=saved))
    second = (
        await _execute(
            {"call_id": "call-dense", "offset": cursor[0], "column": cursor[1], "limit": 2000},
            store=store,
        )
    ).output

    store.read.assert_not_awaited()
    assert "saved copy" not in second
    lines = DENSE.split("\n")
    line, column = cursor
    assert f"{line}: {lines[line - 1][column : column + 10]}" in second


@pytest.mark.asyncio
async def test_a_continuation_whose_event_left_the_session_does_not_read_a_saved_copy(
    router,
) -> None:
    # After rotation the call is no longer in the current session, but this
    # replica has a saved copy with other line breaks.
    saved = SimpleNamespace(
        content="1: saved copy", offset=1, limit=2000, total_lines=1, has_more=False
    )
    store = SimpleNamespace(read=AsyncMock(return_value=saved))

    result = await _execute({"call_id": "call-rotated", "offset": 4, "column": 120}, store=store)

    store.read.assert_not_awaited()
    assert result.is_error
    assert "saved copy" not in result.output
    assert "read_conversation_messages" in result.output
    assert "offset=1 and no column" in result.output


@pytest.mark.asyncio
async def test_another_users_session_is_not_readable(router) -> None:
    output = await _read({"call_id": "call-status"}, user_email="mallory@example.com")

    assert "status: running" not in output


@pytest.mark.asyncio
async def test_unknown_call_without_store_reports_an_error(router) -> None:
    output = await _read({"call_id": "call-missing"})

    assert "Tool output store not available" in output
