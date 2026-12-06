"""Providers can reuse call IDs; a caller never reads another user's saved tool output."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cognis.core.tool_output_store import ToolOutputStore
from cognis.core.tool_router import ToolRouter
from cognis.models.agent import AgentDefinition, AgentPermissions
from cognis.models.session import SessionModel
from cognis.models.tool import Permission, ToolCall, ToolResult
from cognis.store.queries import create_artifact_record
from cognis.tools.builtin.artifact_tools import handle_artifact_tool
from cognis.tools.builtin.tool_output import tool_output_tools
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.conftest import add_tool_output_conversation, make_tool_output_store

ALICE, BOB = "alice@example.com", "bob@example.com"
SHARED_CALL_ID = "call_0"


async def _save(store: ToolOutputStore, owner: str, conversation_id: str, marker: str) -> None:
    await store.save(
        SHARED_CALL_ID,
        f"[[media:1]]\n{marker} body",
        anchors=[
            {
                "anchor": "media:1",
                "kind": "media",
                "start_line": 1,
                "end_line": 2,
                "artifact_candidate": {
                    "source_type": "remote_url",
                    "url": f"https://{marker}.example.org/image.png",
                },
            }
        ],
        owner_email=owner,
        conversation_id=conversation_id,
    )


@pytest.fixture
async def store(tmp_path: Path) -> ToolOutputStore:
    store = await make_tool_output_store(tmp_path)
    await add_tool_output_conversation(store._session_factory, "conv-alice", ALICE)
    await add_tool_output_conversation(store._session_factory, "conv-bob", BOB)
    return store


async def _execute_as(
    store: ToolOutputStore, user: str, conversation_id: str, name: str, arguments: dict
) -> ToolResult:
    """Run a tool output tool through the router as ``user`` in ``conversation_id``."""
    router = ToolRouter(
        guardrails=SimpleNamespace(),
        session_factory=store._session_factory,
        tool_output_store=store,
    )
    registry = ToolRegistry()
    for definition in tool_output_tools():
        registry.register(RegisteredTool(definition=definition))
    session = SessionModel(
        session_id=f"sess-{conversation_id}",
        intaris_session_id=f"sess-{conversation_id}",
        conversation_id=conversation_id,
        user_email=user,
        agent_id="agent-1",
    )
    agent = AgentDefinition(
        agent_id="agent-1",
        owner_email=user,
        name="Agent",
        tools={},
        permissions=AgentPermissions(tool_permissions={"*": Permission.ALLOW}),
    )
    call = ToolCall(call_id="recover", name=name, arguments=arguments)
    return await router.execute(call, session, agent, registry, executor=None)


READS = [
    ("read_tool_output", {"call_id": SHARED_CALL_ID}),
    ("search_tool_output", {"call_id": SHARED_CALL_ID, "pattern": "body"}),
    ("list_tool_output_anchors", {"call_id": SHARED_CALL_ID}),
    ("read_tool_output_anchor", {"call_id": SHARED_CALL_ID, "anchor": "media:1"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "arguments"), READS)
async def test_a_reused_call_id_never_reads_another_users_output(
    store: ToolOutputStore, name: str, arguments: dict
) -> None:
    await _save(store, ALICE, "conv-alice", "alice")

    denied = await _execute_as(store, BOB, "conv-bob", name, arguments)

    assert denied.is_error
    assert "No stored output found" in denied.output
    assert "alice" not in denied.output

    # Bob's own output under the same ID, saved before or after Alice's, is his.
    await _save(store, BOB, "conv-bob", "bob")
    await _save(store, ALICE, "conv-alice", "alice")
    for user, conversation_id, own, other in (
        (BOB, "conv-bob", "bob", "alice"),
        (ALICE, "conv-alice", "alice", "bob"),
    ):
        result = await _execute_as(store, user, conversation_id, name, arguments)
        assert not result.is_error, result.output
        assert other not in result.output
        if name != "list_tool_output_anchors":
            assert f"{own} body" in result.output


@pytest.mark.asyncio
async def test_a_lazy_tool_artifact_ref_resolves_only_the_callers_output(
    store: ToolOutputStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _save(store, BOB, "conv-bob", "bob")
    # Alice's output under the same call ID is the newest one saved.
    await _save(store, ALICE, "conv-alice", "alice")
    fetch = AsyncMock(return_value=ToolResult(output="fetch stopped", is_error=True))
    monkeypatch.setattr(
        "cognis.tools.builtin.artifact_tools._fetch_remote_artifact_candidate", fetch
    )
    ref = f"tool_artifact:{SHARED_CALL_ID}:media:1"

    for metadata in (
        # Bob's own result advertised the ref in this turn ...
        {"authorized_lazy_artifact_refs": [ref]},
        # ... or a later turn finds it through his saved output.
        {},
    ):
        fetch.reset_mock()
        result = await handle_artifact_tool(
            "artifact_read",
            {"artifact_id": ref},
            llm=None,
            artifact_store=store._artifacts,
            session_factory=store._session_factory,
            user_email=BOB,
            runtime_metadata={
                **metadata,
                "conversation_id": "conv-bob",
                "agent_id": f"agent-{BOB}",
                "session_id": "sess-conv-bob",
                "tool_output_store": store,
            },
        )

        assert result.is_error, result.output
        fetch.assert_awaited_once()
        assert fetch.await_args.args[0] == "https://bob.example.org/image.png"


@pytest.mark.asyncio
async def test_a_ref_recovered_from_task_step_logs_resolves_in_the_steps_conversation(
    store: ToolOutputStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_tool_output_conversation(store._session_factory, "conv-step", ALICE)
    await _save(store, ALICE, "conv-step", "step")
    fetch = AsyncMock(
        return_value=ToolResult(
            output="fetched",
            metadata={"content": b"text", "mime_type": "text/plain", "filename": "x.txt"},
        )
    )
    monkeypatch.setattr(
        "cognis.tools.builtin.artifact_tools._fetch_remote_artifact_candidate", fetch
    )
    ref = f"tool_artifact:{SHARED_CALL_ID}:media:1"

    async def materialize(source_conversations: dict[str, str]) -> ToolResult:
        return await handle_artifact_tool(
            "artifact_read",
            {"artifact_id": ref},
            llm=None,
            artifact_store=store._artifacts,
            session_factory=store._session_factory,
            user_email=ALICE,
            runtime_metadata={
                "authorized_lazy_artifact_refs": [ref],
                "lazy_artifact_ref_conversations": source_conversations,
                "conversation_id": "conv-alice",
                "agent_id": f"agent-{ALICE}",
                "session_id": "sess-conv-alice",
                "tool_output_store": store,
            },
        )

    first = await materialize({ref: "conv-step"})
    again = await materialize({ref: "conv-step"})

    assert [call.args[0] for call in fetch.await_args_list] == [
        "https://step.example.org/image.png"
    ]
    assert first.metadata["materialized_artifact_id"] == again.metadata["materialized_artifact_id"]

    # Once the chat has its own output under the same call ID, the bare ref is
    # ambiguous: it is refused rather than bound to either output.
    await _save(store, ALICE, "conv-alice", "chat")
    ambiguous = await materialize({ref: "conv-step"})
    own = await materialize({})

    assert ambiguous.is_error
    assert "ambiguous" in ambiguous.output
    assert [call.args[0] for call in fetch.await_args_list] == [
        "https://step.example.org/image.png",
        "https://chat.example.org/image.png",
    ]
    assert own.metadata["materialized_artifact_id"] != first.metadata["materialized_artifact_id"]


@pytest.mark.asyncio
async def test_a_materialized_tool_artifact_is_reused_only_in_its_conversation(
    store: ToolOutputStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_tool_output_conversation(store._session_factory, "conv-alice-2", ALICE)
    await _save(store, ALICE, "conv-alice", "first")
    await _save(store, ALICE, "conv-alice-2", "second")
    fetch = AsyncMock(
        return_value=ToolResult(
            output="fetched",
            metadata={"content": b"text", "mime_type": "text/plain", "filename": "x.txt"},
        )
    )
    monkeypatch.setattr(
        "cognis.tools.builtin.artifact_tools._fetch_remote_artifact_candidate", fetch
    )

    async def materialize(conversation_id: str) -> ToolResult:
        return await handle_artifact_tool(
            "artifact_read",
            {"artifact_id": f"tool_artifact:{SHARED_CALL_ID}:media:1"},
            llm=None,
            artifact_store=store._artifacts,
            session_factory=store._session_factory,
            user_email=ALICE,
            runtime_metadata={
                "conversation_id": conversation_id,
                "agent_id": f"agent-{ALICE}",
                "session_id": f"sess-{conversation_id}",
                "tool_output_store": store,
            },
        )

    # Before lookups were scoped, a colliding call ID could have cached another
    # user's bytes under this conversation's (call ID, anchor). It is never reused.
    async with store._session_factory() as session:
        stale = await create_artifact_record(
            session,
            artifact_id="att-stale",
            namespace="attachments",
            object_id="att-stale",
            filename="other.txt",
            owner_email=ALICE,
            purpose="tool_artifact",
            kind="text",
            mime_type="text/plain",
            size_bytes=5,
            status="attached",
            conversation_id="conv-alice",
            source_tool_call_id=SHARED_CALL_ID,
            source_anchor="media:1",
        )
        await session.commit()

    first = await materialize("conv-alice")
    again = await materialize("conv-alice")
    second = await materialize("conv-alice-2")
    assert first.metadata["materialized_artifact_id"] != stale.artifact_id

    # The second conversation's own anchor is fetched, not the first one's artifact.
    assert [call.args[0] for call in fetch.await_args_list] == [
        "https://first.example.org/image.png",
        "https://second.example.org/image.png",
    ]
    ids = [result.metadata["materialized_artifact_id"] for result in (first, again, second)]
    assert ids[0] == ids[1] != ids[2]
    assert second.metadata["source_url"] == "https://second.example.org/image.png"
