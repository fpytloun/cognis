"""Nested program calls and large stream items between controller replicas."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import hashlib
import json
import socket
import time
import tracemalloc
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import litellm
import pytest
import uvicorn
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from websockets.asyncio.server import serve

from cognis.api import controller_ws
from cognis.api.controller_ws import handle_controller_executor_websocket
from cognis.core.program_plan import build_effective_program_plan
from cognis.executor.runner import ExecutorRunner
from cognis.models.program import PROGRAM_FULL_RESULTS_PROTOCOL, ProgramRuntimeBinding
from cognis.models.tool import ExecutorCapabilities, ExecutorConfig, ToolCall, ToolResult
from cognis.providers.executor import forwarding
from cognis.providers.executor.bridge_chunks import (
    ChunkAssembly,
    canonical_json_bytes,
    chunk_frames,
    decode_canonical_object,
)
from cognis.providers.executor.forwarding import ForwardedExecutorConnection
from cognis.providers.executor.websocket import WebSocketExecutorConnection
from cognis.tools.builtin.datetime_tools import DATE_ARITHMETIC_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_bridge_request_chunks_live import (
    _EPOCH,
    _EXECUTOR_ID,
    _OWNER_ID,
    _PREVIOUS_CAPABILITIES,
    _REQUESTER_ID,
    _cluster,
    _infer,
    _owner,
    _QuietServer,
)
from tests.unit.test_executor_bridge import _bridge_app, _open
from tests.unit.test_program_bridge_live import (
    _DATE_CALL,
    _controller_loop,
    _ControllerSocket,
    _producing,
    _summarizing,
)

_MIB = 1024 * 1024
# Czech letters take 2 bytes in UTF-8 and 6 in escaped JSON on the bridge.
_LETTERS = "ěščřžýáíéůúťďň"
# Within the executor's 1 MiB budget for a program's nested values (840 KB in
# UTF-8), but 2.5 MB as one escaped bridge frame.
_KERNEL_CHARS = 420_000


def _text(chars: int, seed: str = "") -> str:
    base = seed + _LETTERS
    return (base * (chars // len(base) + 1))[:chars]


def _ascii(size: int, seed: str) -> str:
    """``size`` bytes of text, distinct per seed."""

    base = hashlib.sha256(seed.encode()).hexdigest()
    return (base * (size // len(base) + 1))[:size]


def _sha(value: Any) -> str:
    data = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


@dataclass
class _ProgramCluster:
    owner_url: str
    physical: WebSocketExecutorConnection
    runner: ExecutorRunner
    bridges_done: list[asyncio.Event]
    # The executor's executor.ready parameters, as the owner received them.
    ready_params: dict[str, Any]

    def requester(
        self, capabilities: ExecutorCapabilities | None = None
    ) -> ForwardedExecutorConnection:
        return ForwardedExecutorConnection(
            executor_id=_EXECUTOR_ID,
            capabilities=capabilities or ExecutorCapabilities(),
            owner_id=_OWNER_ID,
            epoch=_EPOCH,
            owner_internal_url=self.owner_url,
            requester_owner_id=_REQUESTER_ID,
            auth_provider=SimpleNamespace(sign_controller_jwt=lambda *_args: "controller-jwt"),
        )


@contextlib.asynccontextmanager
async def _program_cluster() -> AsyncIterator[_ProgramCluster]:
    """The owner replica serves the bridge for a real executor runner with python_execute."""

    physical: asyncio.Future[WebSocketExecutorConnection] = (
        asyncio.get_running_loop().create_future()
    )
    ready_params: dict[str, Any] = {}

    async def executor_endpoint(executor_socket: Any) -> None:
        ready = json.loads(await executor_socket.recv())
        ready_params.update(ready["params"])
        connection = WebSocketExecutorConnection(
            _ControllerSocket(executor_socket),
            _EXECUTOR_ID,
            ExecutorCapabilities(),
            connection_owner=_owner(),
        )
        connection.executor_instance_id = runner.executor_instance_id
        connection._ensure_current_ownership = AsyncMock(return_value=None)  # type: ignore[method-assign]
        transport = connection.negotiate_message_transport(ready["params"].get("message_transport"))
        connection.start_receiver()
        await executor_socket.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": ready["id"],
                    "result": {
                        "status": "registered",
                        "executor_id": _EXECUTOR_ID,
                        "message_transport": transport,
                    },
                }
            )
        )
        physical.set_result(connection)
        await executor_socket.wait_closed()

    app = FastAPI()
    bridges_done: list[asyncio.Event] = []

    @app.websocket("/api/internal/executor-bridge")
    async def bridge(websocket: WebSocket) -> None:
        done = asyncio.Event()
        bridges_done.append(done)
        try:
            await handle_controller_executor_websocket(websocket)
        finally:
            done.set()

    async with serve(executor_endpoint, "127.0.0.1", 0, max_size=None) as executor_server:
        executor_port = executor_server.sockets[0].getsockname()[1]
        runner = ExecutorRunner(
            ExecutorConfig(
                executor_id="remote",
                controller_url=f"ws://127.0.0.1:{executor_port}",
                controller_token=uuid.uuid4().hex,
            )
        )
        runner._refresh_resource_snapshot = AsyncMock(return_value=None)  # type: ignore[method-assign]
        await runner._handle_configure(
            SimpleNamespace(send=AsyncMock()),
            "configure",
            {"enabled_tools": ["python_execute"], "enabled_tool_groups": [], "config": {}},
        )
        serving = asyncio.create_task(runner._connect_and_serve())
        owner_socket = socket.socket()
        owner_socket.bind(("127.0.0.1", 0))
        server = _QuietServer(uvicorn.Config(app, lifespan="off", log_level="error"))
        owner_task = asyncio.create_task(server.serve(sockets=[owner_socket]))
        try:
            connection = await asyncio.wait_for(physical, timeout=30)
            app.state.providers = SimpleNamespace(
                auth=SimpleNamespace(
                    verify_controller_jwt=lambda _token: {
                        "typ": "controller",
                        "sub": _REQUESTER_ID,
                    }
                ),
                executor=SimpleNamespace(
                    websocket=SimpleNamespace(
                        get_local_connection=lambda _executor_id: connection,
                        track_detached_tool_call=lambda _task: None,
                    )
                ),
            )
            app.state.controller_runtime = SimpleNamespace(owner_id=_OWNER_ID)
            app.state.controller_directory = SimpleNamespace(
                get_reachable=AsyncMock(return_value=SimpleNamespace(owner_id=_REQUESTER_ID))
            )
            app.state.executor_connection_ownership = SimpleNamespace(
                is_current=AsyncMock(return_value=True)
            )
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.01)
            yield _ProgramCluster(
                f"http://127.0.0.1:{owner_socket.getsockname()[1]}",
                connection,
                runner,
                bridges_done,
                ready_params,
            )
        finally:
            server.should_exit = True
            await asyncio.gather(owner_task, return_exceptions=True)
            owner_socket.close()
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)
            await runner._program_runtime.close()


@dataclass
class _Program:
    """A python_execute call the requester replica owns, with its nested-call handler."""

    binding: ProgramRuntimeBinding
    call: ToolCall
    # Digests of the arguments each nested tool call delivered to the requester.
    arguments: list[str]


def _program(
    cluster: _ProgramCluster,
    requester: ForwardedExecutorConnection,
    code: str,
    answer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    *,
    child_result: Callable[[ToolCall], Awaitable[ToolResult]] | None = None,
) -> _Program:
    """Bind a program to the requester replica's nested-call handler.

    ``answer`` replaces that handler for tool calls; otherwise the requester's
    real handler shapes ``child_result`` as for any nested call.
    """
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATE_ARITHMETIC_TOOL))
    binding = ProgramRuntimeBinding(
        program_id=uuid.uuid4().hex,
        execution_id=uuid.uuid4().hex,
        scope_id=uuid.uuid4().hex,
        description="Exchange one large nested value.",
        tool_manifest_digest=build_effective_program_plan(registry).plan_hash,
        executor_id=_EXECUTOR_ID,
        executor_instance_id=cluster.runner.executor_instance_id,
    )
    loop = _controller_loop(requester, registry, binding, [], child_result=child_result)
    lookup = loop._handle_program_tool_rpc
    arguments: list[str] = []

    async def handle(connection: Any, params: dict[str, Any]) -> dict[str, Any]:
        if "tool_id" not in params:
            return await lookup(connection, params)
        # The requester replica runs the nested tool; here it answers directly.
        arguments.append(_sha(params["arguments"]))
        assert answer is not None
        return answer(params)

    if answer is not None:
        loop._handle_program_tool_rpc = handle  # type: ignore[method-assign]
    python_execute = next(
        tool
        for tool in cluster.runner._configured_tool_definitions
        if tool.name == "python_execute"
    )
    assert python_execute.descriptor is not None
    call = ToolCall(
        call_id=binding.program_id,
        name="python_execute",
        arguments={"description": "Exchange one large nested value.", "code": code},
        execution_scope_id=binding.scope_id,
        runtime_metadata={
            "program_runtime": binding.model_dump(mode="json"),
            "tool_contract_hash": python_execute.descriptor.schema_hash,
        },
    )
    return _Program(binding, call, arguments)


def _value(text: str) -> dict[str, Any]:
    return {"text": text, "format": "text", "is_error": False, "trust": "untrusted"}


async def _run_program(requester: ForwardedExecutorConnection, program: _Program) -> dict[str, Any]:
    result = await asyncio.wait_for(requester.tool_execute(program.call, timeout_seconds=90), 120)
    assert result.is_error is False, result.output[:600]
    outcome = json.loads(result.output)
    assert outcome["status"] == "completed", outcome
    return outcome["result"]


@pytest.mark.asyncio
async def test_forwarded_program_with_a_lost_kernel_generation_reaches_its_tools() -> None:
    async with _program_cluster() as cluster:
        requester = cluster.requester()
        program = _program(
            cluster,
            requester,
            "value = await cognis.tools.date_arithmetic(\n"
            "    datetime='2026-11-19T08:00:00+00:00', operation='add', days=1\n"
            ")\n"
            "await cognis.emit({'text': value.text})",
            lambda _params: _value("2026-11-20T08:00:00+00:00"),
        )
        # The caller still names the generation of a kernel that is gone, so the
        # executor starts a new one and its nested calls carry the new generation.
        program.call.runtime_metadata["program_runtime"] = program.binding.model_copy(
            update={"expected_generation": 41}
        ).model_dump(mode="json")
        try:
            result = await _run_program(requester, program)
        finally:
            await requester.close()
    assert result == {"text": "2026-11-20T08:00:00+00:00"}


@pytest.mark.asyncio
async def test_kernel_reads_a_nested_result_larger_than_one_bridge_frame() -> None:
    text = _text(_KERNEL_CHARS)
    async with _program_cluster() as cluster:
        requester = cluster.requester()
        program = _program(
            cluster,
            requester,
            "import hashlib\n"
            "value = await cognis.tools.date_arithmetic(\n"
            "    datetime='2026-11-19T08:00:00+00:00', operation='add', days=1\n"
            ")\n"
            "await cognis.emit({'sha': hashlib.sha256(value.text.encode()).hexdigest()})",
            lambda _params: _value(text),
        )
        try:
            result = await _run_program(requester, program)
        finally:
            await requester.close()
    assert result == {"sha": _sha(text)}


@pytest.mark.asyncio
async def test_nested_tool_receives_parameters_larger_than_one_bridge_frame() -> None:
    repeats = _KERNEL_CHARS // len(_LETTERS)
    text = _LETTERS * repeats
    async with _program_cluster() as cluster:
        requester = cluster.requester()
        program = _program(
            cluster,
            requester,
            f"text = {_LETTERS!r} * {repeats}\n"
            "value = await cognis.tools.date_arithmetic(\n"
            "    datetime=text, operation='add', days=1\n"
            ")\n"
            "await cognis.emit({'text': value.text})",
            lambda _params: _value("received"),
        )
        try:
            result = await _run_program(requester, program)
        finally:
            await requester.close()
    assert result == {"text": "received"}
    assert program.arguments == [_sha({"datetime": text, "operation": "add", "days": 1})]


@contextlib.asynccontextmanager
async def _parked_program(
    cluster: _ProgramCluster,
    requester: ForwardedExecutorConnection,
    answer: Callable[[dict[str, Any]], dict[str, Any]],
) -> AsyncIterator[tuple[_Program, Callable[..., Any]]]:
    """Keep a bridged program running and send nested calls as its executor would.

    The executor's program runtime holds a program's nested values to 1 MiB;
    these calls exercise everything from the executor's reverse RPC on.
    """

    program = _program(cluster, requester, "import asyncio\nawait asyncio.sleep(240)", answer)
    running = asyncio.create_task(requester.tool_execute(program.call, timeout_seconds=300))
    sequence = 0

    async def nested_call(arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal sequence
        sequence += 1
        return await cluster.runner._call_controller_program_tool(
            {
                "program_id": program.binding.program_id,
                "execution_id": program.binding.execution_id,
                "scope_id": program.binding.scope_id,
                "executor_id": _EXECUTOR_ID,
                "executor_instance_id": cluster.runner.executor_instance_id,
                "kernel_generation": 1,
                "sequence": sequence,
                "tool_id": "date_arithmetic",
                "schema_hash": "schema",
                "arguments": arguments,
                "value_trust": True,
            }
        )

    try:
        async with asyncio.timeout(60):
            while not cluster.physical._program_tool_call_handlers:
                await asyncio.sleep(0.05)
        yield program, nested_call
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("direction", "size"),
    [
        pytest.param("result", 5 * _MIB, id="result-5MiB"),
        pytest.param("result", 25 * _MIB, id="result-25MiB"),
        pytest.param("params", 5 * _MIB, id="params-5MiB"),
    ],
)
async def test_large_nested_values_cross_the_bridge_intact(direction: str, size: int) -> None:
    text = _ascii(size, direction)
    async with _program_cluster() as cluster:
        requester = cluster.requester()
        answer = (lambda _p: _value(text)) if direction == "result" else (lambda _p: _value("ok"))
        try:
            async with _parked_program(cluster, requester, answer) as (program, nested_call):
                arguments = {"datetime": text if direction == "params" else "now"}
                value = await asyncio.wait_for(nested_call(arguments), 120)
        finally:
            await requester.close()
    assert value["is_error"] is False, value["text"][:300]
    if direction == "result":
        assert len(value["text"]) == size
        assert _sha(value["text"]) == _sha(text)
    else:
        assert value["text"] == "ok"
        assert program.arguments == [_sha(arguments)]


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", [None, "requester", "owner"])
@pytest.mark.parametrize("direction", ["result", "params"])
async def test_mixed_versions_keep_the_single_frame_error(
    monkeypatch: pytest.MonkeyPatch, previous: str | None, direction: str
) -> None:
    if previous is not None:
        module = forwarding if previous == "requester" else controller_ws
        monkeypatch.setattr(module, "BRIDGE_CAPABILITIES", _PREVIOUS_CAPABILITIES)
    text = _text(2 * _MIB, "mixed")
    async with _program_cluster() as cluster:
        requester = cluster.requester()
        answers = [text if direction == "result" else "ok", "ok"]
        try:
            async with _parked_program(cluster, requester, lambda _p: _value(answers.pop(0))) as (
                _program_call,
                nested_call,
            ):
                arguments = {"datetime": text if direction == "params" else "now"}
                try:
                    value: dict[str, Any] | str = await asyncio.wait_for(nested_call(arguments), 60)
                except Exception as exc:
                    value = str(exc)
                # A small nested call still works on the same bridge.
                small = await asyncio.wait_for(nested_call({"datetime": "now"}), 60)
        finally:
            await requester.close()
    assert small["is_error"] is False
    if previous is None:
        assert isinstance(value, dict) and value["is_error"] is False
    elif direction == "result":
        # The requester cannot send the result in one frame.
        assert isinstance(value, dict)
        assert value["text"] == "Nested program callback failed; outcome is unresolved."
    else:
        # The owner cannot send the call in one frame.
        assert value == "Program tool dispatch failed (ValueError)."


def _advertised(cluster: _ProgramCluster) -> ExecutorCapabilities:
    """What the owner persists for the requester's directory from executor.ready."""

    return ExecutorCapabilities(
        program_full_results=cluster.ready_params.get("program_result_protocol")
        == PROGRAM_FULL_RESULTS_PROTOCOL
    )


async def _summarized_over_the_bridge(
    cluster: _ProgramCluster, produced: ToolResult
) -> tuple[dict[str, Any], bool]:
    """Run a program on the requester replica; return its summary and the switch."""

    requester = cluster.requester(_advertised(cluster))
    program = _program(
        cluster, requester, _summarizing(_DATE_CALL), child_result=_producing(produced)
    )
    try:
        result = await _run_program(requester, program)
        full_results = requester.program_full_results
    finally:
        await requester.close()
    return result, full_results


@pytest.mark.asyncio
async def test_forwarded_program_receives_a_complete_result_beyond_the_model_limit() -> None:
    text = _ascii(5 * _MIB, "complete")
    async with _program_cluster() as cluster:
        result, full_results = await _summarized_over_the_bridge(cluster, ToolResult(output=text))
    assert full_results is True
    assert result == {"chars": len(text), "sha256": _sha(text), "truncated": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", ["requester", "owner"])
async def test_forwarded_program_keeps_the_preview_without_program_chunks(
    monkeypatch: pytest.MonkeyPatch, previous: str
) -> None:
    module = forwarding if previous == "requester" else controller_ws
    monkeypatch.setattr(module, "BRIDGE_CAPABILITIES", _PREVIOUS_CAPABILITIES)
    text = _ascii(5 * _MIB, "preview")
    async with _program_cluster() as cluster:
        assert _advertised(cluster).program_full_results is True
        result, full_results = await _summarized_over_the_bridge(cluster, ToolResult(output=text))
    # The executor accepts full results, but this bridge carries one frame only.
    assert full_results is False
    assert result["truncated"] is True
    assert result["chars"] < 60_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "within_budget"),
    [(31 * _MIB, True), (33 * _MIB, False)],
    ids=["31MiB-completes", "33MiB-exceeds-input-budget"],
)
async def test_forwarded_result_is_bounded_by_the_input_budget_with_a_known_outcome(
    size: int, within_budget: bool
) -> None:
    text = _ascii(size, "budget")
    async with _program_cluster() as cluster:
        result, _full_results = await _summarized_over_the_bridge(cluster, ToolResult(output=text))
    if within_budget:
        assert result == {"chars": size, "sha256": _sha(text), "truncated": False}
    else:
        # Not "Nested program callback failed; outcome is unresolved."
        assert result["outcome"] == "known"
        assert "exceeds the 32 MiB input budget" in result["error"]


class _ReceiveGate:
    """Hold the requester's receive loop after it read ``count`` frames of one type."""

    def __init__(self, requester: ForwardedExecutorConnection, frame_type: str, count: int):
        handle = requester._handle_frame
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        seen = 0

        async def handle_frame(receiver_ws: Any, raw: Any) -> None:
            nonlocal seen
            await handle(receiver_ws, raw)
            if json.loads(raw).get("type") == frame_type:
                seen += 1
                if seen == count:
                    self.reached.set()
                    await self.release.wait()

        requester._handle_frame = handle_frame  # type: ignore[method-assign]


class _SendGate:
    """Hold the requester's socket after it sent ``count`` frames of one type."""

    def __init__(self, requester: ForwardedExecutorConnection, frame_type: str, count: int):
        ws = requester._ws
        assert ws is not None
        send = ws.send
        self.reached = asyncio.Event()
        seen = 0

        async def gated(message: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal seen
            await send(message, *args, **kwargs)
            if json.loads(message).get("type") == frame_type:
                seen += 1
                if seen == count:
                    self.reached.set()
                    await asyncio.Event().wait()

        ws.send = gated  # type: ignore[method-assign]


def _assert_requester_idle(requester: ForwardedExecutorConnection) -> None:
    assert requester._program_call_transfers == {}
    assert requester._program_tool_call_tasks == {}
    assert requester._assembly_bytes == 0
    assert requester._active_assemblies == 0
    assert not requester._request_transfer_lock.locked()
    assert not requester._send_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["params", "result"])
async def test_cancel_during_assembly_frees_both_sides(
    monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    # One assembly slot on each side: only an immediate release lets the
    # next transfer in.
    monkeypatch.setattr(forwarding, "BRIDGE_MAX_ACTIVE_ASSEMBLIES", 1)
    monkeypatch.setattr(controller_ws, "BRIDGE_MAX_ACTIVE_ASSEMBLIES", 1)
    big = _ascii(25 * _MIB, "cancelled")
    following = _ascii(5 * _MIB, "following")
    async with _program_cluster() as cluster:
        requester = cluster.requester()
        answers = iter([big, following]) if direction == "result" else iter(["ok", "ok"])
        try:
            async with _parked_program(cluster, requester, lambda _p: _value(next(answers))) as (
                program,
                nested_call,
            ):
                if direction == "params":
                    gate: _ReceiveGate | _SendGate = _ReceiveGate(
                        requester, "program_call_chunk", 3
                    )
                    first = asyncio.create_task(nested_call({"datetime": big}))
                else:
                    first = asyncio.create_task(nested_call({"datetime": "now"}))
                    await asyncio.wait_for(requester._ensure_open(), 10)
                    async with asyncio.timeout(30):
                        while not requester._program_tool_call_tasks:
                            await asyncio.sleep(0)
                    gate = _SendGate(requester, "program_result_chunk", 3)
                await asyncio.wait_for(gate.reached.wait(), 60)
                # The executor gives up on the nested call mid-transfer.
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
                if isinstance(gate, _ReceiveGate):
                    await asyncio.sleep(0.5)
                    gate.release.set()
                async with asyncio.timeout(30):
                    while requester._program_call_transfers or requester._program_tool_call_tasks:
                        await asyncio.sleep(0.05)
                _assert_requester_idle(requester)
                arguments = {"datetime": following if direction == "params" else "now"}
                value = await asyncio.wait_for(nested_call(arguments), 120)
        finally:
            await requester.close()
    assert value["is_error"] is False, value["text"][:300]
    if direction == "result":
        assert _sha(value["text"]) == _sha(following)
    else:
        # The cancelled parameters never reached the nested tool.
        assert program.arguments == [_sha(arguments)]


@pytest.mark.asyncio
async def test_idle_bridge_keeps_no_nested_transfer_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    size = 5 * _MIB
    # The owner admits one transfer of this size at a time: a leaked budget
    # makes the last call fail.
    monkeypatch.setattr(controller_ws, "BRIDGE_MAX_ACTIVE_ASSEMBLIES", 1)
    monkeypatch.setattr(controller_ws, "BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES", 2 * size)
    answers: list[str] = []
    async with _program_cluster() as cluster:
        requester = cluster.requester()
        try:
            async with _parked_program(cluster, requester, lambda _p: _value(answers.pop(0))) as (
                _program_call,
                nested_call,
            ):
                answers.append("warm-up")
                await nested_call({"datetime": "now"})
                gc.collect()
                tracemalloc.start()
                try:
                    baseline = tracemalloc.get_traced_memory()[0]
                    for index in range(2):
                        answers.append(_ascii(size, f"result-{index}"))
                        assert (await nested_call({"datetime": "now"}))["is_error"] is False
                        answers.append("ok")
                        params = {"datetime": _ascii(size, f"params-{index}")}
                        assert (await nested_call(params))["is_error"] is False
                        del params
                    await asyncio.sleep(0.1)
                    gc.collect()
                    retained = tracemalloc.get_traced_memory()[0] - baseline
                finally:
                    tracemalloc.stop()
                _assert_requester_idle(requester)
                answers.append(_ascii(size, "last"))
                last = await nested_call({"datetime": "now"})
        finally:
            await requester.close()
    # Nothing near one transfer stays allocated on either replica.
    assert retained < _MIB, f"{retained} bytes retained while idle"
    assert last["is_error"] is False


@pytest.mark.asyncio
async def test_large_model_stream_item_crosses_replicas(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _text(3 * _MIB, "stream")
    async with _cluster(monkeypatch) as cluster:

        async def acompletion(**_kwargs: Any) -> AsyncIterator[dict[str, Any]]:
            async def stream() -> AsyncIterator[dict[str, Any]]:
                yield {"choices": [{"delta": {"content": text}, "finish_reason": None}]}
                yield {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {}}

            return stream()

        monkeypatch.setattr(litellm, "acompletion", acompletion)
        requester = cluster.requester()
        try:
            chunks = await asyncio.wait_for(
                _infer(requester, [{"role": "user", "content": "Ahoj"}], []), 60
            )
        finally:
            await requester.close()
    assert [chunk.get("error") for chunk in chunks] == [None, None]
    assert _sha(chunks[0]["content"]) == _sha(text)
    assert chunks[-1]["done"] is True


def test_large_tool_progress_reaches_the_requester() -> None:
    chunk = _text(2 * _MIB, "progress")
    app, connection, _ownership = _bridge_app(
        SimpleNamespace(
            verify_controller_jwt=lambda _token: {"typ": "controller", "sub": "controller-a:boot-a"}
        )
    )

    async def tool_execute(
        tool_call: Any,
        timeout_seconds: int | None = None,
        output_chunk_callback: Any = None,
        *,
        on_sent: Any = None,
    ) -> ToolResult:
        await on_sent(connection.connection_owner.executor_id, connection.executor_instance_id)
        await output_chunk_callback(chunk, "stdout")
        return ToolResult(output="done", is_error=False)

    connection.tool_execute = tool_execute  # type: ignore[method-assign]
    with TestClient(app) as client, client.websocket_connect("/api/internal/executor-bridge") as ws:
        opened = _open(ws, protocol_version=2, capabilities=["event_chunks_v1"])
        assert opened["negotiated_capabilities"] == ["event_chunks_v1"]
        ws.send_json(
            {
                "type": "call",
                "call_id": "progress",
                "operation": "tool",
                "timeout_seconds": 30,
                "payload": {"tool_call": {"call_id": "tool-1", "name": "bash", "arguments": {}}},
            }
        )
        assert ws.receive_json()["type"] == "accepted"
        start = ws.receive_json()
        assert (start["type"], start["event"]) == ("event_start", "tool.progress")
        assembly = ChunkAssembly.start(
            start,
            label="event",
            chunk_bytes=controller_ws.BRIDGE_CHUNK_BYTES,
            max_bytes=controller_ws.BRIDGE_CHUNKED_MAX_BYTES,
            max_chunks=controller_ws.BRIDGE_MAX_CHUNKS,
        )
        frame = ws.receive_json()
        while frame["type"] == "event_chunk":
            assembly.add(frame)
            frame = ws.receive_json()
        assert frame["type"] == "event_end"
        payload = decode_canonical_object(assembly.finish(frame), assembly.sha256, label="event")
        assert ws.receive_json()["result"]["output"] == "done"
    assert payload == {"chunk": chunk, "stream": "stdout"}


class _StalledRequester:
    """A requester socket that stops reading once the bridge is open."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.stalled = False

    async def accept(self) -> None:
        return None

    async def receive_json(self) -> dict[str, Any]:
        return await self.incoming.get()

    async def send_json(self, frame: dict[str, Any]) -> None:
        if self.stalled:
            await asyncio.Event().wait()
        self.sent.append(frame)

    async def close(self, **_kwargs: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_owner_retires_bridge_when_a_write_misses_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(controller_ws, "BRIDGE_SEND_TIMEOUT_SECONDS", 0.2)
    app, _connection, _ownership = _bridge_app(
        SimpleNamespace(
            verify_controller_jwt=lambda _token: {"typ": "controller", "sub": "controller-a:boot-a"}
        )
    )
    ws = _StalledRequester(app)
    bridge = asyncio.create_task(handle_controller_executor_websocket(ws))  # type: ignore[arg-type]
    try:
        ws.incoming.put_nowait(
            {
                "type": "open",
                "token": "controller-token",
                "requester_owner_id": "controller-a:boot-a",
                "executor_id": "exec-1",
                "target_owner_id": "controller-b:boot-b",
                "target_epoch": 7,
                "protocol_version": 2,
                "capabilities": [],
            }
        )
        async with asyncio.timeout(5):
            while not ws.sent:
                await asyncio.sleep(0.01)
        assert ws.sent[0]["type"] == "opened"
        ws.stalled = True
        ws.incoming.put_nowait(
            {
                "type": "call",
                "call_id": "stalled",
                "operation": "rpc",
                "timeout_seconds": 5,
                "payload": {"method": "fs.read", "params": {}},
            }
        )
        # The requester stopped reading: the bridge ends instead of waiting.
        await asyncio.wait_for(asyncio.shield(bridge), 3)
    finally:
        bridge.cancel()
        await asyncio.gather(bridge, return_exceptions=True)


_REQUESTER_AUTH = SimpleNamespace(
    verify_controller_jwt=lambda _token: {"typ": "controller", "sub": "controller-a:boot-a"}
)


@dataclass
class _OwnerProgram:
    """An owner replica serving one bridged program on a physical executor connection."""

    app: Any
    physical: WebSocketExecutorConnection
    ownership: Any
    binding: ProgramRuntimeBinding
    params: dict[str, Any]
    # The executor-side nested call; the test may cancel it.
    nested: asyncio.Future[asyncio.Task[None]]
    finish: asyncio.Event

    @property
    def binding_key(self) -> list[str]:
        binding = self.binding
        return [
            binding.executor_id,
            str(binding.executor_instance_id),
            binding.scope_id,
            binding.execution_id,
            binding.program_id,
        ]

    def start_call(self) -> dict[str, Any]:
        return {
            "type": "call",
            "call_id": "bridge-program",
            "operation": "tool",
            "timeout_seconds": 60,
            "payload": {
                "tool_call": {
                    "call_id": self.binding.program_id,
                    "name": "python_execute",
                    "arguments": {"description": self.binding.description, "code": "pass"},
                    "runtime_metadata": {"program_runtime": self.binding.model_dump(mode="json")},
                }
            },
        }


def _owner_program(arguments: dict[str, Any] | None = None) -> _OwnerProgram:
    app, stub, ownership = _bridge_app(_REQUESTER_AUTH)
    physical = WebSocketExecutorConnection(
        SimpleNamespace(),
        stub.connection_owner.executor_id,
        ExecutorCapabilities(),
        connection_owner=stub.connection_owner,
    )
    physical.executor_instance_id = stub.executor_instance_id
    physical._send_rpc_message = AsyncMock()  # type: ignore[method-assign]
    app.state.providers.executor.websocket.get_local_connection = lambda _executor_id: physical
    binding = ProgramRuntimeBinding(
        program_id="program-1",
        execution_id="execution-1",
        scope_id="scope-1",
        description="Call one tool.",
        tool_manifest_digest="plan-1",
        executor_id=physical.executor_id,
        executor_instance_id=physical.executor_instance_id,
    )
    params = {
        "program_id": binding.program_id,
        "execution_id": binding.execution_id,
        "scope_id": binding.scope_id,
        "executor_id": binding.executor_id,
        "executor_instance_id": binding.executor_instance_id,
        "kernel_generation": 1,
        "sequence": 1,
        "tool_id": "date_arithmetic",
        "schema_hash": "schema",
        "arguments": arguments if arguments is not None else {"datetime": "now"},
    }
    nested: asyncio.Future[asyncio.Task[None]] | None = None
    finish = asyncio.Event()

    async def execute_program(
        tool_call: ToolCall,
        timeout_seconds: int | None = None,
        output_chunk_callback: Any = None,
        *,
        on_sent: Any = None,
    ) -> ToolResult:
        del tool_call, timeout_seconds, output_chunk_callback
        await on_sent(physical.executor_id, physical.executor_instance_id)
        assert program.nested is not None
        program.nested.set_result(
            asyncio.create_task(physical._answer_program_tool_call("nested", params))
        )
        await finish.wait()
        return ToolResult(output="program finished")

    physical.tool_execute = execute_program  # type: ignore[method-assign]
    program = _OwnerProgram(app, physical, ownership, binding, params, nested, finish)  # type: ignore[arg-type]
    return program


class _OwnerSocket:
    """The requester's end of an owner bridge, driven directly by the test."""

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.arrived = asyncio.Event()
        # A synchronous stall inside one write, as a late event loop would cause.
        self.stall_on: Callable[[dict[str, Any]], float] = lambda _frame: 0.0
        # A slow write that lets the event loop run, as a busy network would.
        self.delay_on: Callable[[dict[str, Any]], float] = lambda _frame: 0.0
        self.closed = False

    async def accept(self) -> None:
        return None

    async def receive_json(self) -> dict[str, Any]:
        return await self.incoming.get()

    async def send_json(self, frame: dict[str, Any]) -> None:
        if self.closed:
            raise RuntimeError('Cannot call "send" once a close message has been sent.')
        stall = self.stall_on(frame)
        if stall:
            time.sleep(stall)
        await asyncio.sleep(self.delay_on(frame))
        self.sent.append(frame)
        self.arrived.set()

    async def close(self, **_kwargs: Any) -> None:
        self.closed = True

    async def next(self, frame_type: str) -> dict[str, Any]:
        async with asyncio.timeout(5):
            while True:
                for frame in self.sent:
                    if frame.get("type") == frame_type and not frame.get("_seen"):
                        frame["_seen"] = True
                        return frame
                self.arrived.clear()
                await self.arrived.wait()

    def types(self) -> list[str]:
        return [str(frame.get("type")) for frame in self.sent]


@contextlib.asynccontextmanager
async def _owner_bridge(
    program: _OwnerProgram, capabilities: list[str]
) -> AsyncIterator[_OwnerSocket]:
    program.nested = asyncio.get_running_loop().create_future()
    ws = _OwnerSocket()
    # The handler reads the application state through its socket.
    ws.app = program.app  # type: ignore[attr-defined]
    bridge = asyncio.create_task(handle_controller_executor_websocket(ws))  # type: ignore[arg-type]
    ws.incoming.put_nowait(
        {
            "type": "open",
            "token": "controller-token",
            "requester_owner_id": "controller-a:boot-a",
            "executor_id": program.physical.executor_id,
            "target_owner_id": program.physical.connection_owner.owner_id,
            "target_epoch": program.physical.connection_owner.epoch,
            "protocol_version": 2,
            "capabilities": capabilities,
        }
    )
    try:
        opened = await ws.next("opened")
        assert set(opened["negotiated_capabilities"]) == set(capabilities)
        yield ws
    finally:
        program.finish.set()
        bridge.cancel()
        await asyncio.gather(bridge, return_exceptions=True)
        if program.nested.done():
            task = program.nested.result()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


_PROGRAM_CAPABILITIES = ["result_chunks_v1", "program_rpc_v1", "program_rpc_chunks_v1"]


def _result_frames(
    program: _OwnerProgram, request_id: str, value: dict[str, Any], *, call_id: str
) -> list[dict[str, Any]]:
    return list(
        chunk_frames(
            "program_result",
            call_id,
            canonical_json_bytes(value),
            label="nested program result",
            chunk_bytes=controller_ws.BRIDGE_CHUNK_BYTES,
            max_chunks=controller_ws.BRIDGE_MAX_CHUNKS,
            frame_ceiling=controller_ws.BRIDGE_CHUNK_FRAME_BYTES,
            start_fields={"binding_key": program.binding_key, "program_sequence": 1},
            frame_fields={"request_id": request_id},
        )
    )


@pytest.mark.asyncio
async def test_owner_drops_a_result_whose_nested_call_ended_during_its_checks() -> None:
    program = _owner_program()
    async with _owner_bridge(program, _PROGRAM_CAPABILITIES) as ws:
        ws.incoming.put_nowait(program.start_call())
        call = await ws.next("program_tool_call")
        checking = asyncio.Event()
        release = asyncio.Event()

        async def is_current(_owner: Any) -> bool:
            checking.set()
            await release.wait()
            return True

        program.ownership.is_current = is_current
        frames = _result_frames(
            program, call["request_id"], _value(_ascii(_MIB, "late")), call_id="bridge-program"
        )
        ws.incoming.put_nowait(frames[0])
        await asyncio.wait_for(checking.wait(), 5)
        # The executor gives up on the nested call during the owner's checks.
        nested = await program.nested
        nested.cancel()
        await asyncio.gather(nested, return_exceptions=True)
        release.set()
        for frame in frames[1:]:
            ws.incoming.put_nowait(frame)
        await asyncio.sleep(0.2)
        # The bridge stays up and its parent call still finishes on it.
        assert not ws.closed
        program.finish.set()
        result = await ws.next("result")
    assert result["result"]["output"] == "program finished"


@pytest.mark.asyncio
async def test_owner_returns_a_cancelled_result_slot_before_the_next_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(controller_ws, "BRIDGE_MAX_ACTIVE_ASSEMBLIES", 1)
    program = _owner_program()
    async with _owner_bridge(program, [*_PROGRAM_CAPABILITIES, "request_chunks_v1"]) as ws:
        ws.incoming.put_nowait(program.start_call())
        call = await ws.next("program_tool_call")
        frames = _result_frames(
            program, call["request_id"], _value(_ascii(_MIB, "cancelled")), call_id="bridge-program"
        )
        # The requester cancels a partial result and starts a request at once.
        ws.incoming.put_nowait(frames[0])
        ws.incoming.put_nowait(frames[1])
        ws.incoming.put_nowait(
            {
                "type": "program_tool_call_cancel",
                "call_id": "bridge-program",
                "request_id": call["request_id"],
            }
        )
        request = list(
            chunk_frames(
                "call",
                "following",
                canonical_json_bytes({"method": "fs.read", "params": {"blob": _ascii(_MIB, "r")}}),
                label="forwarded request",
                chunk_bytes=controller_ws.BRIDGE_CHUNK_BYTES,
                max_chunks=controller_ws.BRIDGE_MAX_CHUNKS,
                frame_ceiling=controller_ws.BRIDGE_CHUNK_FRAME_BYTES,
                start_fields={"operation": "rpc", "timeout_seconds": 30},
            )
        )
        ws.incoming.put_nowait(request[0])
        await asyncio.sleep(0.2)
        refusals = [
            frame
            for frame in ws.sent
            if frame.get("type") == "error" and frame.get("call_id") == "following"
        ]
    assert refusals == []


def test_owner_keeps_the_order_of_a_large_and_a_small_progress_item() -> None:
    big = _ascii(2 * _MIB, "big")
    app, connection, _ownership = _bridge_app(_REQUESTER_AUTH)

    async def tool_execute(
        tool_call: Any,
        timeout_seconds: int | None = None,
        output_chunk_callback: Any = None,
        *,
        on_sent: Any = None,
    ) -> ToolResult:
        await on_sent(connection.connection_owner.executor_id, connection.executor_instance_id)
        # The physical connection runs each progress callback as its own task.
        first = asyncio.create_task(output_chunk_callback(big, "stdout"))
        await asyncio.sleep(0)
        second = asyncio.create_task(output_chunk_callback("small", "stdout"))
        await asyncio.gather(first, second)
        return ToolResult(output="done", is_error=False)

    connection.tool_execute = tool_execute  # type: ignore[method-assign]
    with TestClient(app) as client, client.websocket_connect("/api/internal/executor-bridge") as ws:
        _open(ws, protocol_version=2, capabilities=["event_chunks_v1"])
        ws.send_json(
            {
                "type": "call",
                "call_id": "progress",
                "operation": "tool",
                "timeout_seconds": 30,
                "payload": {"tool_call": {"call_id": "tool-1", "name": "bash", "arguments": {}}},
            }
        )
        kinds: list[str] = []
        while True:
            frame = ws.receive_json()
            kinds.append(frame["type"])
            if frame["type"] == "result":
                break
    events = [kind for kind in kinds if kind.startswith("event")]
    assert events[0] == "event_start"
    assert events.index("event_end") < events.index("event")


@pytest.mark.asyncio
async def test_owner_rejects_result_chunks_naming_another_call() -> None:
    program = _owner_program()
    async with _owner_bridge(program, _PROGRAM_CAPABILITIES) as ws:
        ws.incoming.put_nowait(program.start_call())
        call = await ws.next("program_tool_call")
        frames = _result_frames(
            program, call["request_id"], _value(_ascii(_MIB, "mixed")), call_id="bridge-program"
        )
        for frame in frames[:-1]:
            ws.incoming.put_nowait(frame)
        ws.incoming.put_nowait({**frames[-1], "call_id": "another-call"})
        nested = await program.nested
        value = await asyncio.wait_for(asyncio.shield(nested), 10)
    del value
    answer = program.physical._send_rpc_message.await_args.args[0]["result"]
    assert answer["is_error"] is True
    assert answer["outcome_certainty"] == "unknown"


@pytest.mark.asyncio
async def test_owner_writes_nothing_after_a_missed_transfer_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(controller_ws, "BRIDGE_ASSEMBLY_TIMEOUT_SECONDS", 0.3)
    program = _owner_program(arguments={"datetime": _ascii(2 * _MIB, "params")})
    async with _owner_bridge(program, _PROGRAM_CAPABILITIES) as ws:
        # The event loop stalls past the transfer deadline inside the first chunk.
        ws.stall_on = lambda frame: (
            0.4 if frame.get("type") == "program_call_chunk" and frame.get("sequence") == 0 else 0.0
        )
        ws.incoming.put_nowait(program.start_call())
        await ws.next("program_call_chunk")
        await asyncio.sleep(0.3)
        written = ws.types()
    assert written.count("program_call_chunk") == 1
    assert "program_call_end" not in written


def _requester(capabilities: set[str]) -> tuple[ForwardedExecutorConnection, Any]:
    connection = ForwardedExecutorConnection(
        executor_id=_EXECUTOR_ID,
        capabilities=ExecutorCapabilities(),
        owner_id=_OWNER_ID,
        epoch=_EPOCH,
        owner_internal_url="http://controller-b:8000",
        requester_owner_id=_REQUESTER_ID,
        auth_provider=SimpleNamespace(sign_controller_jwt=lambda *_args: "jwt"),
    )
    socket_ = SimpleNamespace(
        sent=[],
        stall_on=lambda _frame: 0.0,
        transport=SimpleNamespace(abort=lambda: None),
    )

    async def send(raw: str) -> None:
        frame = json.loads(raw)
        stall = socket_.stall_on(frame)
        if stall:
            # Another callback stalls the event loop after the writer has
            # queued its next step, so the writer resumes before any timer.
            asyncio.get_running_loop().call_soon(time.sleep, stall)
        socket_.sent.append(frame)
        await asyncio.sleep(0)

    socket_.send = send
    connection._ws = socket_  # type: ignore[assignment]
    connection._connected = True
    connection._negotiated_capabilities = {"program_rpc_v1", *capabilities}
    return connection, socket_


_BINDING_KEY = [_EXECUTOR_ID, "instance-1", "scope-1", "execution-1", "program-1"]


def _program_params(sequence: int = 1, **overrides: Any) -> dict[str, Any]:
    return {
        "executor_id": _EXECUTOR_ID,
        "executor_instance_id": "instance-1",
        "scope_id": "scope-1",
        "execution_id": "execution-1",
        "program_id": "program-1",
        "kernel_generation": 1,
        "sequence": sequence,
        "tool_id": "date_arithmetic",
        "arguments": {"datetime": _ascii(_MIB, "params")},
        **overrides,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["binding", "sequence"])
async def test_requester_dispatches_only_parameters_matching_their_transfer(
    mismatch: str,
) -> None:
    connection, ws = _requester({"program_rpc_chunks_v1"})
    handler = AsyncMock(return_value=_value("ran"))
    # Both programs are live, so only the transfer check can refuse the call.
    connection._program_tool_call_handlers[tuple(_BINDING_KEY)] = handler
    connection._program_tool_call_handlers[(*_BINDING_KEY[:4], "program-2")] = handler
    other = {"program_id": "program-2"} if mismatch == "binding" else {"sequence": 2}
    frames = chunk_frames(
        "program_call",
        "bridge-program",
        canonical_json_bytes(_program_params(**other)),
        label="nested program call",
        chunk_bytes=forwarding.BRIDGE_CHUNK_BYTES,
        max_chunks=forwarding.BRIDGE_MAX_CHUNKS,
        frame_ceiling=forwarding.BRIDGE_CHUNK_FRAME_BYTES,
        start_fields={"binding_key": _BINDING_KEY, "program_sequence": 1},
        frame_fields={"request_id": "request-1"},
    )
    try:
        for frame in frames:
            await connection._handle_frame(ws, json.dumps(frame))
        await asyncio.sleep(0.05)
        handler.assert_not_awaited()
        [answer] = [frame for frame in ws.sent if frame["type"] == "program_tool_call_result"]
        assert answer["result"]["is_error"] is True
        assert connection._assembly_bytes == 0
    finally:
        connection._ws = None
        await connection.close()


@pytest.mark.asyncio
async def test_requester_writes_nothing_after_a_missed_transfer_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(forwarding, "BRIDGE_ASSEMBLY_TIMEOUT_SECONDS", 0.3)
    connection, ws = _requester({"program_rpc_chunks_v1"})
    connection._program_tool_call_handlers[tuple(_BINDING_KEY)] = AsyncMock(
        return_value=_value(_ascii(2 * _MIB, "result"))
    )
    # The event loop stalls past the transfer deadline inside the first chunk.
    ws.stall_on = lambda frame: (
        0.4 if frame.get("type") == "program_result_chunk" and frame.get("sequence") == 0 else 0.0
    )
    try:
        await connection._handle_frame(
            ws,
            json.dumps(
                {
                    "type": "program_tool_call",
                    "call_id": "bridge-program",
                    "request_id": "request-1",
                    "params": _program_params(arguments={"datetime": "now"}),
                }
            ),
        )
        async with asyncio.timeout(5):
            while connection._program_tool_call_tasks:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        written = [frame["type"] for frame in ws.sent]
    finally:
        connection._ws = None
        await connection.close()
    assert written.count("program_result_chunk") == 1
    assert "program_result_end" not in written


@pytest.mark.asyncio
async def test_requester_bounds_the_bytes_of_unread_large_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Room for two 2 MiB events waiting for their consumers on this connection.
    monkeypatch.setattr(forwarding, "BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES", 5 * _MIB)
    connection, ws = _requester({"event_chunks_v1"})
    streams = {}
    for call_id in ("stream-a", "stream-b"):
        pending = forwarding._PendingCall(
            asyncio.get_running_loop().create_future(), submitted=True, written=True
        )
        pending.ws = ws
        connection._pending[call_id] = pending
        streams[call_id] = pending

    async def event(call_id: str, seed: str) -> None:
        for frame in chunk_frames(
            "event",
            call_id,
            canonical_json_bytes({"content": _ascii(2 * _MIB, seed)}),
            label="event",
            chunk_bytes=forwarding.BRIDGE_CHUNK_BYTES,
            max_chunks=forwarding.BRIDGE_MAX_CHUNKS,
            frame_ceiling=forwarding.BRIDGE_CHUNK_FRAME_BYTES,
            start_fields={"event": "llm.chunk"},
        ):
            await connection._handle_frame(ws, json.dumps(frame))

    try:
        await event("stream-a", "a1")
        await event("stream-b", "b1")
        assert [pending.events.qsize() for pending in streams.values()] == [1, 1]
        # Neither consumer took its event: a third one would pass the limit,
        # so its call ends as an overflow; the other call goes on.
        await event("stream-b", "b2")
        assert streams["stream-b"].future.done()
        assert "overflow" in str(streams["stream-b"].future.exception())
        assert not streams["stream-a"].future.done()
        # The overflowed call's consumer never reads again; its unread large
        # event must not stay in memory once it no longer counts.
        assert streams["stream-b"].events.qsize() == 0
        assert streams["stream-b"].queued_event_bytes == 0
        # Taking an event makes room for the next one.
        first = streams["stream-a"].events.get_nowait()
        assert connection._take_event(streams["stream-a"], first) == {
            "content": _ascii(2 * _MIB, "a1")
        }
        await event("stream-a", "a2")
        assert streams["stream-a"].events.qsize() == 1
        assert not streams["stream-a"].future.done()
        assert connection._assembly_bytes == 0
        assert connection._active_assemblies == 0
    finally:
        connection._ws = None
        await connection.close()


@contextlib.asynccontextmanager
async def _plain_owner(capabilities: list[str]) -> AsyncIterator[tuple[_OwnerSocket, Any]]:
    """An owner bridge over the stub executor connection, driven frame by frame."""

    app, connection, _ownership = _bridge_app(_REQUESTER_AUTH)
    ws = _OwnerSocket()
    # The handler reads the application state through its socket.
    ws.app = app  # type: ignore[attr-defined]
    bridge = asyncio.create_task(handle_controller_executor_websocket(ws))  # type: ignore[arg-type]
    owner = connection.connection_owner
    ws.incoming.put_nowait(
        {
            "type": "open",
            "token": "controller-token",
            "requester_owner_id": "controller-a:boot-a",
            "executor_id": owner.executor_id,
            "target_owner_id": owner.owner_id,
            "target_epoch": owner.epoch,
            "protocol_version": 2,
            "capabilities": capabilities,
        }
    )
    try:
        await ws.next("opened")
        yield ws, connection
    finally:
        bridge.cancel()
        await asyncio.gather(bridge, return_exceptions=True)


@pytest.mark.asyncio
async def test_owner_progress_is_not_cut_off_by_the_executor_callback_fence() -> None:
    # The executor connection runs each progress callback under its ownership
    # fence (five seconds in production). Writing a large item can take longer.
    fence = 0.3
    big = _ascii(2 * _MIB, "fenced")
    async with _plain_owner(["event_chunks_v1"]) as (ws, connection):
        # Every chunk of the large item takes a while to write.
        ws.delay_on = lambda frame: 0.05 if frame.get("type") == "event_chunk" else 0.0

        async def tool_execute(
            tool_call: Any,
            timeout_seconds: int | None = None,
            output_chunk_callback: Any = None,
            *,
            on_sent: Any = None,
        ) -> ToolResult:
            await on_sent(connection.connection_owner.executor_id, connection.executor_instance_id)
            for chunk in (big, "small"):
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(fence):
                        await output_chunk_callback(chunk, "stdout")
            return ToolResult(output="done", is_error=False)

        connection.tool_execute = tool_execute
        ws.incoming.put_nowait(
            {
                "type": "call",
                "call_id": "progress",
                "operation": "tool",
                "timeout_seconds": 30,
                "payload": {"tool_call": {"call_id": "tool-1", "name": "bash", "arguments": {}}},
            }
        )
        await ws.next("result")
        frames = [frame for frame in ws.sent if frame.get("call_id") == "progress"]
    kinds = [frame["type"] for frame in frames]
    # The large item arrives whole, then the small one, then the result.
    assert kinds[0] == "accepted"
    assert kinds[1] == "event_start"
    end = kinds.index("event_end")
    assert set(kinds[2:end]) == {"event_chunk"}
    assert kinds[end + 1 :] == ["event", "result"]
    assembly = ChunkAssembly.start(
        frames[1],
        label="event",
        chunk_bytes=controller_ws.BRIDGE_CHUNK_BYTES,
        max_bytes=controller_ws.BRIDGE_CHUNKED_MAX_BYTES,
        max_chunks=controller_ws.BRIDGE_MAX_CHUNKS,
    )
    for frame in frames[2:end]:
        assembly.add(frame)
    payload = decode_canonical_object(assembly.finish(frames[end]), assembly.sha256, label="event")
    assert payload == {"chunk": big, "stream": "stdout"}
    assert frames[end + 1]["payload"] == {"chunk": "small", "stream": "stdout"}


@pytest.mark.asyncio
async def test_owner_returns_a_broken_transfer_slot_before_the_next_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(controller_ws, "BRIDGE_MAX_ACTIVE_ASSEMBLIES", 1)

    def request(call_id: str) -> list[dict[str, Any]]:
        return list(
            chunk_frames(
                "call",
                call_id,
                canonical_json_bytes(
                    {"method": "fs.read", "params": {"blob": _ascii(_MIB, call_id)}}
                ),
                label="forwarded request",
                chunk_bytes=controller_ws.BRIDGE_CHUNK_BYTES,
                max_chunks=controller_ws.BRIDGE_MAX_CHUNKS,
                frame_ceiling=controller_ws.BRIDGE_CHUNK_FRAME_BYTES,
                start_fields={"operation": "rpc", "timeout_seconds": 30},
            )
        )

    async with _plain_owner(["request_chunks_v1"]) as (ws, _connection):
        broken, following = request("broken"), request("following")
        # An out-of-order chunk breaks the first transfer, and the next
        # request starts right behind it.
        ws.incoming.put_nowait(broken[0])
        ws.incoming.put_nowait(broken[2])
        ws.incoming.put_nowait(following[0])
        await asyncio.sleep(0.2)
        refusals = [
            frame
            for frame in ws.sent
            if frame.get("type") == "error" and frame.get("call_id") == "following"
        ]
    assert refusals == []


class _RequesterSocket:
    """The owner's end of a requester bridge: the test pushes owner frames."""

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.transport = SimpleNamespace(abort=self.disconnect)

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self.disconnect()

    def disconnect(self) -> None:
        self.incoming.put_nowait(None)

    def push(self, frame: dict[str, Any]) -> None:
        self.incoming.put_nowait(json.dumps(frame))

    def push_chunked_event(self, call_id: str, event: str, payload: dict[str, Any]) -> None:
        for frame in chunk_frames(
            "event",
            call_id,
            canonical_json_bytes(payload),
            label="event",
            chunk_bytes=forwarding.BRIDGE_CHUNK_BYTES,
            max_chunks=forwarding.BRIDGE_MAX_CHUNKS,
            frame_ceiling=forwarding.BRIDGE_CHUNK_FRAME_BYTES,
            start_fields={"event": event},
        ):
            self.push(frame)

    def __aiter__(self) -> _RequesterSocket:
        return self

    async def __anext__(self) -> str:
        raw = await self.incoming.get()
        if raw is None:
            raise StopAsyncIteration
        return raw

    async def call_id(self, index: int = 0) -> str:
        """The call ID of the ``index``-th call sent on this bridge."""

        async with asyncio.timeout(5):
            while (
                len(calls := [frame["call_id"] for frame in self.sent if frame["type"] == "call"])
                <= index
            ):
                await asyncio.sleep(0)
        return calls[index]


def _bridged_requester() -> tuple[ForwardedExecutorConnection, _RequesterSocket]:
    """A requester whose bridge is open and whose owner frames the test pushes."""

    connection = ForwardedExecutorConnection(
        executor_id=_EXECUTOR_ID,
        capabilities=ExecutorCapabilities(),
        owner_id=_OWNER_ID,
        epoch=_EPOCH,
        owner_internal_url="http://controller-b:8000",
        requester_owner_id=_REQUESTER_ID,
        auth_provider=SimpleNamespace(sign_controller_jwt=lambda *_args: "jwt"),
    )
    ws = _RequesterSocket()
    connection._ws = ws  # type: ignore[assignment]
    connection._connected = True
    connection._negotiated_capabilities = {"result_chunks_v1", "event_chunks_v1"}
    connection._receiver = asyncio.create_task(connection._receive_loop())
    return connection, ws


async def _disconnected(connection: ForwardedExecutorConnection, ws: _RequesterSocket) -> None:
    ws.disconnect()
    async with asyncio.timeout(5):
        while connection.connected:
            await asyncio.sleep(0)


async def _settled(connection: ForwardedExecutorConnection, call_id: str) -> None:
    """Wait until the requester handled the call's result."""

    pending = connection._pending[call_id]
    async with asyncio.timeout(5):
        while not pending.future.done():
            await asyncio.sleep(0)


async def _taken_by_the_wait(connection: ForwardedExecutorConnection, call_id: str) -> None:
    """Wait until the consumer's event wait took a large event it has not resumed with.

    The wait's getter takes the event in one loop iteration; the consumer resumes
    two callbacks later (the wait's completion callback, then its own wakeup).
    Polling once per iteration therefore sees this state before the consumer
    resumes, whatever the order within an iteration.
    """

    pending = connection._pending[call_id]
    async with asyncio.timeout(5):
        while not (connection._unread_event_bytes and pending.events.empty()):
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_inference_keeps_its_answer_when_the_bridge_drops_after_the_result() -> None:
    item = {"type": "message", "content": _ascii(3 * _MIB, "model-item")}
    connection, ws = _bridged_requester()
    stream = connection.llm_complete_stream("request-1", [], "model")
    try:
        first = asyncio.create_task(anext(stream))
        call_id = await ws.call_id()
        ws.push({"type": "accepted", "call_id": call_id})
        ws.push({"type": "event", "call_id": call_id, "event": "llm.chunk", "payload": {"x": 1}})
        assert await asyncio.wait_for(first, 5) == {"x": 1}
        # The consumer pauses while the rest of the answer arrives, the
        # call succeeds and the bridge drops.
        ws.push_chunked_event(call_id, "llm.chunk", {"responses_output_item": item})
        done = {"done": True, "finish_reason": "stop", "usage": {"output_tokens": 7}}
        ws.push({"type": "event", "call_id": call_id, "event": "llm.chunk", "payload": done})
        ws.push({"type": "result", "call_id": call_id, "result": {}})
        await _disconnected(connection, ws)
        # The consumer resumes and reads the whole answer.
        assert await asyncio.wait_for(anext(stream), 5) == {"responses_output_item": item}
        assert await asyncio.wait_for(anext(stream), 5) == done
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert connection._unread_event_bytes == 0
    finally:
        await stream.aclose()
        await connection.close()


@pytest.mark.asyncio
async def test_tool_progress_survives_a_bridge_drop_after_the_result() -> None:
    big = _ascii(3 * _MIB, "progress")
    connection, ws = _bridged_requester()
    received: list[str] = []
    paused = asyncio.Event()
    resume = asyncio.Event()

    async def output(chunk: str, _stream: str | None) -> None:
        received.append(chunk)
        if len(received) == 1:
            paused.set()
            await resume.wait()

    call = asyncio.create_task(
        connection.tool_execute(
            ToolCall(call_id="tool-1", name="bash", arguments={}),
            timeout_seconds=30,
            output_chunk_callback=output,
        )
    )
    try:
        call_id = await ws.call_id()
        ws.push({"type": "accepted", "call_id": call_id})
        progress = {"chunk": "first", "stream": "stdout"}
        ws.push(
            {"type": "event", "call_id": call_id, "event": "tool.progress", "payload": progress}
        )
        await asyncio.wait_for(paused.wait(), 5)
        ws.push_chunked_event(call_id, "tool.progress", {"chunk": big, "stream": "stdout"})
        result = {"output": "done", "is_error": False}
        ws.push({"type": "result", "call_id": call_id, "result": result})
        await _disconnected(connection, ws)
        resume.set()
        tool_result = await asyncio.wait_for(call, 5)
        assert tool_result.output == "done"
        assert received == ["first", big]
        assert connection._unread_event_bytes == 0
    finally:
        resume.set()
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await connection.close()


@pytest.mark.asyncio
async def test_unread_answer_counts_until_its_caller_lets_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Room for one unread 3 MiB event on the connection.
    monkeypatch.setattr(forwarding, "BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES", 5 * _MIB)
    connection, ws = _bridged_requester()
    stream = connection.llm_complete_stream("request-1", [], "model")
    gc.collect()
    tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        first = asyncio.create_task(anext(stream))
        call_id = await ws.call_id()
        ws.push({"type": "accepted", "call_id": call_id})
        ws.push({"type": "event", "call_id": call_id, "event": "llm.chunk", "payload": {"x": 1}})
        assert await asyncio.wait_for(first, 5) == {"x": 1}
        del first
        ws.push_chunked_event(
            call_id, "llm.chunk", {"responses_output_item": {"text": _ascii(3 * _MIB, "a")}}
        )
        ws.push({"type": "result", "call_id": call_id, "result": {}})
        await _disconnected(connection, ws)

        # The unread answer still counts after the bridge dropped: on the
        # replacement bridge, another call's large event does not fit beside it.
        replacement = _RequesterSocket()
        connection._ws = replacement  # type: ignore[assignment]
        connection._connected = True
        other = forwarding._PendingCall(
            asyncio.get_running_loop().create_future(), submitted=True, written=True
        )
        other.ws = replacement  # type: ignore[assignment]
        connection._pending["other"] = other
        for frame in chunk_frames(
            "event",
            "other",
            canonical_json_bytes({"content": _ascii(3 * _MIB, "b")}),
            label="event",
            chunk_bytes=forwarding.BRIDGE_CHUNK_BYTES,
            max_chunks=forwarding.BRIDGE_MAX_CHUNKS,
            frame_ceiling=forwarding.BRIDGE_CHUNK_FRAME_BYTES,
            start_fields={"event": "llm.chunk"},
        ):
            await connection._handle_frame(replacement, json.dumps(frame))
        del frame
        assert other.future.done()
        assert "overflow" in str(other.future.exception())
        del other

        # The caller lets go without reading it.
        await stream.aclose()
        assert connection._unread_event_bytes == 0
        await asyncio.sleep(0.05)
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - baseline
    finally:
        tracemalloc.stop()
        await stream.aclose()
        connection._connected = False
        await connection.close()
    # With the bridge idle, nothing request-sized is left.
    assert retained < _MIB, f"{retained} bytes retained while idle"


@pytest.mark.asyncio
async def test_inference_keeps_its_answer_when_the_bridge_closes_after_the_result() -> None:
    item = {"type": "message", "content": _ascii(3 * _MIB, "closed")}
    connection, ws = _bridged_requester()
    stream = connection.llm_complete_stream("request-1", [], "model")
    try:
        first = asyncio.create_task(anext(stream))
        call_id = await ws.call_id()
        ws.push({"type": "accepted", "call_id": call_id})
        ws.push({"type": "event", "call_id": call_id, "event": "llm.chunk", "payload": {"x": 1}})
        assert await asyncio.wait_for(first, 5) == {"x": 1}
        ws.push_chunked_event(call_id, "llm.chunk", {"responses_output_item": item})
        done = {"done": True, "finish_reason": "stop"}
        ws.push({"type": "event", "call_id": call_id, "event": "llm.chunk", "payload": done})
        ws.push({"type": "result", "call_id": call_id, "result": {}})
        await _settled(connection, call_id)
        # The proxy is torn down before the paused consumer resumes.
        await connection.close()
        assert await asyncio.wait_for(anext(stream), 5) == {"responses_output_item": item}
        assert await asyncio.wait_for(anext(stream), 5) == done
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert connection._unread_event_bytes == 0
    finally:
        await stream.aclose()
        await connection.close()


@pytest.mark.asyncio
async def test_cancelled_tool_call_returns_the_event_its_wait_already_took() -> None:
    connection, ws = _bridged_requester()
    received: list[str] = []
    first_read = asyncio.Event()

    async def output(chunk: str, _stream: str | None) -> None:
        received.append(chunk)
        first_read.set()

    call = asyncio.create_task(
        connection.tool_execute(
            ToolCall(call_id="tool-1", name="bash", arguments={}),
            timeout_seconds=30,
            output_chunk_callback=output,
        )
    )
    try:
        call_id = await ws.call_id()
        ws.push({"type": "accepted", "call_id": call_id})
        progress = {"chunk": "first", "stream": "stdout"}
        ws.push(
            {"type": "event", "call_id": call_id, "event": "tool.progress", "payload": progress}
        )
        # The callback does not suspend, so the consumer is back in its event
        # wait before this test runs again.
        await asyncio.wait_for(first_read.wait(), 5)
        ws.push_chunked_event(
            call_id, "tool.progress", {"chunk": _ascii(3 * _MIB, "held"), "stream": "stdout"}
        )
        await _taken_by_the_wait(connection, call_id)
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        assert call.cancelled()
        assert received == ["first"]
        assert connection._unread_event_bytes == 0
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await connection.close()


@pytest.mark.asyncio
async def test_cancelled_tool_call_stays_cancelled_when_its_wait_took_a_malformed_event() -> None:
    connection, ws = _bridged_requester()
    first_read = asyncio.Event()

    async def output(_chunk: str, _stream: str | None) -> None:
        first_read.set()

    call = asyncio.create_task(
        connection.tool_execute(
            ToolCall(call_id="tool-1", name="bash", arguments={}),
            timeout_seconds=30,
            output_chunk_callback=output,
        )
    )
    try:
        call_id = await ws.call_id()
        ws.push({"type": "accepted", "call_id": call_id})
        progress = {"chunk": "first", "stream": "stdout"}
        ws.push(
            {"type": "event", "call_id": call_id, "event": "tool.progress", "payload": progress}
        )
        await asyncio.wait_for(first_read.wait(), 5)
        pending = connection._pending[call_id]
        # Queued from this task, so the consumer's getter has not run yet.
        malformed = {"type": "event", "call_id": call_id, "event": "tool.progress", "payload": 1}
        await connection._handle_frame(ws, json.dumps(malformed))
        assert pending.events.qsize() == 1
        # The getter takes it on its next step; the consumer resumes two
        # callbacks later, so this poll cancels it while the getter holds it.
        async with asyncio.timeout(5):
            while not pending.events.empty():
                await asyncio.sleep(0)
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        assert call.cancelled()
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await connection.close()


@pytest.mark.asyncio
async def test_large_event_fits_after_a_cancelled_stream_lets_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Room for one unread 3 MiB event on the connection.
    monkeypatch.setattr(forwarding, "BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES", 5 * _MIB)
    connection, ws = _bridged_requester()
    stream = connection.llm_complete_stream("request-1", [], "model")
    other = connection.llm_complete_stream("request-2", [], "model")
    readers: list[asyncio.Task[dict[str, Any]]] = []
    try:
        reader = asyncio.create_task(anext(stream))
        readers.append(reader)
        call_id = await ws.call_id()
        ws.push({"type": "accepted", "call_id": call_id})
        ws.push({"type": "event", "call_id": call_id, "event": "llm.chunk", "payload": {"x": 1}})
        assert await asyncio.wait_for(reader, 5) == {"x": 1}
        reader = asyncio.create_task(anext(stream))
        readers.append(reader)
        # The reader's first step was scheduled before this task's next one,
        # so it is parked in the call's event wait when the item arrives.
        await asyncio.sleep(0)
        ws.push_chunked_event(
            call_id, "llm.chunk", {"responses_output_item": {"text": _ascii(3 * _MIB, "a")}}
        )
        await _taken_by_the_wait(connection, call_id)
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        assert reader.cancelled()

        # Another call's 3 MiB item fits once the cancelled stream let go.
        item = {"responses_output_item": {"text": _ascii(3 * _MIB, "b")}}
        other_reader = asyncio.create_task(anext(other))
        readers.append(other_reader)
        other_id = await ws.call_id(1)
        ws.push({"type": "accepted", "call_id": other_id})
        ws.push_chunked_event(other_id, "llm.chunk", item)
        assert await asyncio.wait_for(other_reader, 5) == item
    finally:
        for task in readers:
            task.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        await stream.aclose()
        await other.aclose()
        await connection.close()


@pytest.mark.asyncio
async def test_event_frame_fields_do_not_change_the_unread_event_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Room for one unread 3 MiB event on the connection.
    monkeypatch.setattr(forwarding, "BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES", 5 * _MIB)
    connection, ws = _bridged_requester()
    stream = connection.llm_complete_stream("request-1", [], "model")
    try:
        first = asyncio.create_task(anext(stream))
        call_id = await ws.call_id()
        ws.push({"type": "accepted", "call_id": call_id})
        ws.push(
            {
                "type": "event",
                "call_id": call_id,
                "event": "llm.chunk",
                "payload": {"x": 1},
                "_queued_bytes": 4 * _MIB,
            }
        )
        assert await asyncio.wait_for(first, 5) == {"x": 1}
        # The consumer pauses: the second unread 3 MiB item does not fit
        # beside the first, whatever the earlier frame carried.
        for seed in ("a", "b"):
            ws.push_chunked_event(
                call_id, "llm.chunk", {"responses_output_item": {"text": _ascii(3 * _MIB, seed)}}
            )
        ws.push({"type": "result", "call_id": call_id, "result": {}})
        await _disconnected(connection, ws)
        failure = await asyncio.wait_for(anext(stream), 5)
        assert failure["error"] == "Forwarded event queue overflow"
        assert connection._unread_event_bytes == 0
    finally:
        await stream.aclose()
        await connection.close()
