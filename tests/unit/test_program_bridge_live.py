"""Nested program calls across a real executor registration and WebSocket bridge."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from cognis.core.agent_loop import AgentLoop, _ProgramInvocation
from cognis.core.program_plan import build_effective_program_plan
from cognis.core.tool_router import ToolRouter
from cognis.executor.runner import ExecutorRunner
from cognis.models.agent import AgentDefinition, AgentPermissions
from cognis.models.program import PROGRAM_FULL_RESULTS_PROTOCOL, ProgramRuntimeBinding
from cognis.models.session import SessionModel
from cognis.models.tool import (
    ExecutorCapabilities,
    ExecutorConfig,
    Permission,
    ToolCall,
    ToolResult,
)
from cognis.providers.executor.websocket import WebSocketExecutorConnection
from cognis.runtime_context import current_user_email
from cognis.tools.builtin.datetime_tools import DATE_ARITHMETIC_TOOL, handle_date_arithmetic
from cognis.tools.executor.definitions import BASH_TOOL, WEB_FETCH_TOOL
from cognis.tools.executor.web.backends.formatting import build_fetch_tool_result
from cognis.tools.registry import RegisteredTool, ToolRegistry


class _ControllerSocket:
    """Adapt a websockets server socket to the controller's Starlette boundary."""

    def __init__(self, socket: Any) -> None:
        self.socket = socket

    async def send_text(self, text: str) -> None:
        await self.socket.send(text)

    async def send_json(self, frame: dict[str, Any]) -> None:
        await self.send_text(json.dumps(frame))

    async def receive_json(self) -> dict[str, Any]:
        try:
            return json.loads(await self.socket.recv())
        except ConnectionClosed as exc:
            raise WebSocketDisconnect(code=1000) from exc

    async def close(self, **kwargs: Any) -> None:
        await self.socket.close(**kwargs)


class _ApprovingGuardrails:
    async def evaluate(self, *args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        return SimpleNamespace(
            decision="approve",
            reasoning="Program bridge test",
            risk="low",
            path="test",
            latency_ms=0,
            call_id="program-bridge-evaluation",
        )


def _controller_loop(
    connection: WebSocketExecutorConnection,
    registry: ToolRegistry,
    binding: ProgramRuntimeBinding,
    appended_as: list[str | None],
    legacy_executor: bool = False,
    child_result: Callable[[ToolCall], Awaitable[ToolResult]] | None = None,
    real_bash: bool = False,
) -> AgentLoop:
    """Agent loop owning one live python_execute; children run the real tool handler.

    ``child_result`` replaces the date arithmetic handler as the producer.
    ``real_bash`` sends children through a real router to the executor's bash.
    """
    loop = AgentLoop.__new__(AgentLoop)
    loop._program_invocations = {
        binding.program_id: _ProgramInvocation(
            context=SimpleNamespace(
                turn_id=uuid.uuid4().hex,
                current_turn_cycle_index=1,
                on_tool_call_callback=None,
                on_tool_result_callback=None,
            ),
            parent_call=ToolCall(call_id=binding.program_id, name="python_execute", arguments={}),
            connection=connection,
            program_context=binding,
            program_plan=build_effective_program_plan(registry),
            max_calls=4,
            max_concurrency=2,
        )
    }
    loop._program_invocations_lock = asyncio.Lock()
    loop._get_tool_registry = lambda _context: registry
    loop._get_classified_tool_registry = lambda _context, current: current
    loop._record_execution_evidence = lambda *_args, **_kwargs: None

    async def flush(_context: Any, events: list[Any], *, reason: str) -> None:
        # Intaris appends derive the session owner from these context variables.
        appended_as.append(current_user_email.get())

    loop._flush_events_incremental = flush

    router = ToolRouter.__new__(ToolRouter)
    router.llm = None

    async def execute_controller_tool(_context: Any, call: ToolCall) -> ToolResult:
        if real_bash:
            session = SessionModel(
                session_id=binding.scope_id,
                conversation_id=binding.scope_id,
                user_email="owner@example.com",
                agent_id="test-agent",
            )
            agent = AgentDefinition(
                agent_id=session.agent_id,
                owner_email=session.user_email,
                name="test",
                permissions=AgentPermissions(tool_permissions={"bash": Permission.EVALUATE}),
            )
            return await ToolRouter(guardrails=_ApprovingGuardrails()).execute(
                call, session, agent, registry, connection
            )
        if child_result is None:
            output = await handle_date_arithmetic(call.arguments, None)  # type: ignore[arg-type]
            produced = ToolResult(output=json.dumps(output), is_error=False)
        else:
            produced = await child_result(call)
        # The router frames results for the model exactly as for a direct call,
        # truncating them at the tools' default 50,000-character model limit.
        return router._sanitize_result(
            call.name,
            produced,
            50_000,
            call_id=call.call_id,
            content_trust="untrusted",
        )

    async def persist(_context: Any, _call: ToolCall, result: ToolResult) -> ToolResult:
        return result

    loop.execute_controller_tool = execute_controller_tool
    loop.persist_controller_tool_output = persist
    handler = loop._program_tool_rpc_handler(connection)
    if legacy_executor:
        # Executors before ToolValue.trust do not request it.
        async def legacy_handler(params: dict[str, Any]) -> dict[str, Any]:
            value = await handler({k: v for k, v in params.items() if k != "value_trust"})
            # Old controller replicas and executors forbid unknown fields.
            assert "trust" not in value
            return value

        connection.register_program_tool_call_handler(binding, legacy_handler)
    else:
        connection.register_program_tool_call_handler(binding, handler)
    return loop


async def _run_python_execute(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    description: str,
    code: str,
    legacy_executor: bool = False,
    full_results_executor: bool = True,
    child_result: Callable[[ToolCall], Awaitable[ToolResult]] | None = None,
    real_bash: bool = False,
) -> tuple[ToolResult, bool, list[str | None]]:
    """Run one python_execute through a real executor registration and WebSocket.

    ``full_results_executor=False`` drops the executor's full-results protocol
    from its ready message, as an executor built before it would send it.
    Returns the tool result, whether the executor connection was still open when
    it arrived, and the users that appended the child call events.
    """
    monkeypatch.setenv("COGNIS_PTC_STATE_PATH", str(tmp_path / "state-ledger.json"))
    registered_id = f"maitrea-{uuid.uuid4().hex[:8]}"
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATE_ARITHMETIC_TOOL))
    registry.register(RegisteredTool(definition=WEB_FETCH_TOOL))
    if real_bash:
        registry.register(RegisteredTool(definition=BASH_TOOL))
    outcome: asyncio.Future[tuple[ToolResult, bool]] = asyncio.get_running_loop().create_future()
    appended_as: list[str | None] = []

    async def controller(socket: Any) -> None:
        ready = json.loads(await socket.recv())
        params = ready["params"]
        if not full_results_executor:
            params.pop("program_result_protocol")
        connection = WebSocketExecutorConnection(
            _ControllerSocket(socket), registered_id, ExecutorCapabilities()
        )
        connection.executor_instance_id = runner.executor_instance_id
        connection._ensure_current_ownership = AsyncMock(return_value=True)  # type: ignore[method-assign]
        transport = connection.negotiate_message_transport(params.get("message_transport"))
        # The same executor.ready negotiation as cognis.api.executor_ws.
        connection.capabilities.program_full_results = (
            params.get("program_result_protocol") == PROGRAM_FULL_RESULTS_PROTOCOL
        )
        connection.start_receiver()
        # The turn's identity is set after the receiver task already exists,
        # exactly as for a long-lived executor connection in production.
        current_user_email.set("owner@example.com")
        await socket.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": ready["id"],
                    "result": {
                        "status": "registered",
                        "executor_id": registered_id,
                        "message_transport": transport,
                    },
                }
            )
        )
        binding = ProgramRuntimeBinding(
            program_id=uuid.uuid4().hex,
            execution_id=uuid.uuid4().hex,
            scope_id=uuid.uuid4().hex,
            description="Search for a tool, then call it.",
            tool_manifest_digest=build_effective_program_plan(registry).plan_hash,
            executor_id=registered_id,
            executor_instance_id=connection.executor_instance_id,
        )
        _controller_loop(
            connection, registry, binding, appended_as, legacy_executor, child_result, real_bash
        )
        python_execute = next(
            tool for tool in runner._configured_tool_definitions if tool.name == "python_execute"
        )
        assert python_execute.descriptor is not None
        try:
            result = await connection.tool_execute(
                ToolCall(
                    call_id=binding.program_id,
                    name="python_execute",
                    arguments={"description": description, "code": code},
                    execution_scope_id=binding.scope_id,
                    runtime_metadata={
                        "program_runtime": binding.model_dump(mode="json"),
                        "tool_contract_hash": python_execute.descriptor.schema_hash,
                    },
                ),
                timeout_seconds=60,
            )
        except BaseException as exc:
            outcome.set_exception(exc)
        else:
            outcome.set_result((result, connection.connected))
        await socket.wait_closed()

    async with serve(controller, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        # The standalone CLI starts every executor with this placeholder id.
        runner = ExecutorRunner(
            ExecutorConfig(
                executor_id="remote",
                controller_url=f"ws://127.0.0.1:{port}",
                controller_token=uuid.uuid4().hex,
            )
        )
        runner._refresh_resource_snapshot = AsyncMock(return_value=None)  # type: ignore[method-assign]
        await runner._handle_configure(
            SimpleNamespace(send=AsyncMock()),
            "configure",
            {
                "enabled_tools": ["python_execute", *(["bash"] if real_bash else [])],
                "enabled_tool_groups": [],
                "config": {},
            },
        )
        serving = asyncio.create_task(runner._connect_and_serve())
        try:
            result, connected = await asyncio.wait_for(outcome, timeout=90)
        finally:
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)
            await runner._program_runtime.close()
    return result, connected, appended_as


@pytest.mark.asyncio
async def test_nested_bash_reports_producer_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, _, _ = await _run_python_execute(
        tmp_path,
        monkeypatch,
        description="Read large bash output.",
        code=(
            "value = await cognis.tools.bash("
            'command="python -c \'print(\\"x\\" * 450000)\'")\n'
            "await cognis.emit({'truncated': value.truncated})"
        ),
        real_bash=True,
    )
    assert not result.is_error, result.output
    program = json.loads(result.output)
    assert program["status"] == "completed", program
    assert program["result"] == {"truncated": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_executor", [False, True])
async def test_cli_executor_runs_nested_search_and_tool_call_through_controller_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_executor: bool
) -> None:
    """Regression: CLI executors (placeholder id) never accepted their registration.

    The controller assigns the executor identity from the token, so the runner's
    configured id ("remote") differs from the registered id. Program RPC then had
    no validated connection and every nested call failed before admission.

    Regression: child calls ran on the connection's receiver task without the
    turn's user identity, so Intaris rejected their event appends.
    """
    result, _connected, appended_as = await _run_python_execute(
        tmp_path,
        monkeypatch,
        description="Search for date arithmetic and add one day.",
        code=(
            "import json\n"
            "found = await cognis.tools.search('date_arithmetic')\n"
            "value = await cognis.tools.date_arithmetic(\n"
            "    datetime='2026-11-19T08:00:00+00:00', operation='add', days=1\n"
            ")\n"
            "text = value.text\n"
            "if value.trust is None:\n"
            "    text = text.split('\\n', 1)[1].rsplit('\\n', 1)[0]\n"
            "await cognis.emit({\n"
            "    'found': [tool['name'] for tool in found],\n"
            "    'result': json.loads(text)['result']['iso'],\n"
            "    'data_iso': (value.data or {}).get('result', {}).get('iso'),\n"
            "    'format': value.format,\n"
            "    'trust': value.trust,\n"
            "    'wrapped': value.text.startswith('<tool_result id='),\n"
            "})"
        ),
        legacy_executor=legacy_executor,
    )

    assert result.is_error is False, result.output
    program = json.loads(result.output)
    assert program["status"] == "completed", program
    assert program["result"] == {
        "found": ["date_arithmetic"],
        "result": "2026-11-20T08:00:00+00:00",
        # JSON output is parsed and the model trust wrapper becomes metadata;
        # an executor that cannot carry ``trust`` keeps the framed text.
        **(
            {"data_iso": None, "format": "text", "trust": None, "wrapped": True}
            if legacy_executor
            else {
                "data_iso": "2026-11-20T08:00:00+00:00",
                "format": "structured",
                "trust": "untrusted",
                "wrapped": False,
            }
        ),
    }
    assert program["nested_admitted"] == program["nested_completed"] == 1
    # Child call and result events are appended as the turn's user.
    assert appended_as == ["owner@example.com", "owner@example.com"]


_MIB = 1024 * 1024
# Two- and three-byte UTF-8 characters, none of which JSON escapes.
_NON_ASCII_UNIT = "Příliš žluťoučký kůň úpěl ďábelské ódy 漢字テキスト "


def _summarizing(tool_call: str) -> str:
    """Program that emits only a summary of one nested result, or its error."""
    return (
        "import hashlib\n"
        "try:\n"
        f"    value = await {tool_call}\n"
        "except ToolExecutionError as exc:\n"
        "    await cognis.emit({'error': str(exc), 'outcome': exc.outcome_certainty})\n"
        "else:\n"
        "    await cognis.emit({\n"
        "        'chars': len(value.text),\n"
        "        'sha256': hashlib.sha256(value.text.encode()).hexdigest(),\n"
        "        'truncated': value.truncated,\n"
        "    })"
    )


_DATE_CALL = (
    "cognis.tools.date_arithmetic(datetime='2026-11-19T08:00:00+00:00', operation='add', days=1)"
)


def _producing(result: ToolResult) -> Callable[[ToolCall], Awaitable[ToolResult]]:
    async def produce(_call: ToolCall) -> ToolResult:
        return result

    return produce


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "full_results_executor", [True, False], ids=["full-results-executor", "older-executor"]
)
async def test_large_result_reaches_the_program_complete_only_when_the_executor_accepts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_results_executor: bool
) -> None:
    """A 5 MiB result is a hundred times the 50,000-character model limit.

    An executor that advertises full program results gets it complete. An older
    executor, whose budget is 1 MiB, keeps getting the model preview.
    """
    text = "".join(f"line {index:07d} {'x' * 50}\n" for index in range(5 * _MIB // 64))
    assert len(text.encode()) == 5 * _MIB

    result, _connected, _appended_as = await _run_python_execute(
        tmp_path,
        monkeypatch,
        description="Summarize one large result.",
        code=_summarizing(_DATE_CALL),
        full_results_executor=full_results_executor,
        child_result=_producing(ToolResult(output=text)),
    )

    program = json.loads(result.output)
    assert program["status"] == "completed", program
    if full_results_executor:
        assert program["result"] == {
            "chars": len(text),
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "truncated": False,
        }
    else:
        assert program["result"]["truncated"] is True
        assert program["result"]["chars"] < 60_000


@pytest.mark.asyncio
async def test_program_receives_the_full_web_fetch_page_behind_its_compact_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = (
        "# Large page\n\n"
        + "".join(f"Paragraph {index}: {'lorem ipsum ' * 20}\n\n" for index in range(12_000))
        + "END-OF-PAGE-MARKER\n"
    )
    fetched = build_fetch_tool_result(url="https://example.com/large", content=content)
    page = fetched.metadata["stored_output"]
    # The producer returns a 12,000-character preview and keeps the page aside.
    assert len(fetched.output) < 20_000 < len(page)
    assert page.endswith("END-OF-PAGE-MARKER")

    result, _connected, _appended_as = await _run_python_execute(
        tmp_path,
        monkeypatch,
        description="Summarize one large fetched page.",
        code=_summarizing("cognis.tools.web_fetch(url='https://example.com/large')"),
        child_result=_producing(fetched),
    )

    program = json.loads(result.output)
    assert program["status"] == "completed", program
    assert program["result"] == {
        "chars": len(page),
        "sha256": hashlib.sha256(page.encode()).hexdigest(),
        "truncated": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "full_results_executor", [True, False], ids=["full-results-executor", "older-executor"]
)
async def test_producer_preview_without_a_full_copy_stays_marked_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_results_executor: bool
) -> None:
    preview = "first rows of a longer listing\n"

    result, _connected, _appended_as = await _run_python_execute(
        tmp_path,
        monkeypatch,
        description="Summarize one producer preview.",
        code=_summarizing(_DATE_CALL),
        full_results_executor=full_results_executor,
        child_result=_producing(ToolResult(output=preview, metadata={"producer_truncated": True})),
    )

    program = json.loads(result.output)
    assert program["status"] == "completed", program
    assert program["result"] == {
        "chars": len(preview),
        "sha256": hashlib.sha256(preview.encode()).hexdigest(),
        "truncated": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("utf8_bytes", "within_budget"),
    [(31 * _MIB, True), (33 * _MIB, False)],
    ids=["31MiB-completes", "33MiB-exceeds-input-budget"],
)
async def test_non_ascii_nested_result_near_32_mib_is_bounded_by_the_input_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, utf8_bytes: int, within_budget: bool
) -> None:
    """The input budget, not the executor socket, bounds a large non-ASCII result.

    ASCII-escaped JSON would double these characters past the 32 MiB WebSocket
    message limit, so the result must travel as raw UTF-8 in chunks. A result
    larger than the whole budget fails its call with a known outcome, as it does
    across controller replicas.
    """
    text = _NON_ASCII_UNIT * (utf8_bytes // len(_NON_ASCII_UNIT.encode()))

    result, connected, _appended_as = await _run_python_execute(
        tmp_path,
        monkeypatch,
        description="Summarize one large non-ASCII page.",
        code=_summarizing(_DATE_CALL),
        child_result=_producing(ToolResult(output=text)),
    )

    program = json.loads(result.output)
    assert connected
    assert program["status"] == "completed", program
    if within_budget:
        assert program["result"] == {
            "chars": len(text),
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "truncated": False,
        }
    else:
        assert program["result"]["outcome"] == "known"
        assert "exceeds the 32 MiB input budget" in program["result"]["error"]
