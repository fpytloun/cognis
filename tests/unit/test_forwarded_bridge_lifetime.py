"""Requester-side lifetime of forwarded calls on the controller executor bridge."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gc
import hashlib
import json
import math
import secrets
import socket
import time
import tracemalloc
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from cognis.models.tool import ExecutorCapabilities, ToolCall
from cognis.providers.executor import forwarding
from cognis.providers.executor.forwarding import (
    ForwardedDeliveryError,
    ForwardedExecutorConnection,
)

_REQUEST_BYTES = 512 * 1024
_RESULT_BYTES = 2 * 1024 * 1024
_CHUNK_BYTES = 180 * 1024


class _Owner:
    """Owner controller fake that answers by behavior and keeps no request frames.

    Writes of a frame type listed in ``holds`` block until the event is set,
    as a congested socket would. Writes of a type listed in ``stall`` never
    complete; only aborting the transport ends them.
    """

    def __init__(
        self,
        holds: dict[str, asyncio.Event],
        *,
        chunked_behaviors: list[str] | None = None,
        stall: frozenset[str] = frozenset(),
    ) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.holds = holds
        self.stall = stall
        self.aborted = asyncio.Event()
        self.transport = SimpleNamespace(abort=self._abort)
        self.blocked: Counter[str] = Counter()
        self.seen: list[tuple[str, str]] = []
        self.request_chunks = chunked_behaviors is not None
        # Chunked requests are answered by the next queued behavior, because
        # this fake does not reassemble them. The queue outlives reconnects.
        self.chunked_behaviors = chunked_behaviors if chunked_behaviors is not None else []

    def _abort(self) -> None:
        self.aborted.set()
        self.incoming.put_nowait(None)

    def _reply(self, frame: dict[str, Any]) -> None:
        self.incoming.put_nowait(json.dumps(frame))

    async def send(self, raw: str) -> None:
        if self.aborted.is_set():
            raise ConnectionResetError("Transport aborted")
        frame = json.loads(raw)
        del raw
        kind = str(frame["type"])
        hold = self.holds.get(kind)
        if hold is not None and not hold.is_set():
            self.blocked[kind] += 1
            try:
                await hold.wait()
            finally:
                self.blocked[kind] -= 1
        if kind in self.stall:
            await self.aborted.wait()
            raise ConnectionResetError("Transport aborted")
        if kind == "open":
            capabilities = ["result_chunks_v1", "program_rpc_v1"]
            if self.request_chunks:
                capabilities.append("request_chunks_v1")
            self._reply(
                {
                    "type": "opened",
                    "owner_id": frame["target_owner_id"],
                    "epoch": frame["target_epoch"],
                    "protocol_version": 2,
                    "capabilities": capabilities,
                    "negotiated_capabilities": sorted(capabilities),
                }
            )
            return
        call_id = str(frame.get("call_id") or "")
        if kind == "call_start" and self.chunked_behaviors[:1] == ["reject"]:
            self.chunked_behaviors.pop(0)
            self.seen.append(("reject", call_id))
            self._reply(
                {
                    "type": "error",
                    "call_id": call_id,
                    "delivery_state": "not_sent",
                    "code": "executor_bridge_capacity",
                    "message": "Forwarded request assembly limit exceeded",
                }
            )
            return
        if kind == "call_end":
            behavior = self.chunked_behaviors.pop(0)
            self.seen.append((behavior, call_id))
            self._reply({"type": "accepted", "call_id": call_id})
            if behavior == "ok":
                self._reply({"type": "result", "call_id": call_id, "result": {"ok": True}})
            return
        if kind != "call":
            self.seen.append((kind, call_id))
            return
        operation = frame["operation"]
        payload = frame["payload"]
        behavior = str(
            payload.get("method")
            or (payload.get("tool_call") or {}).get("name")
            or payload.get("model")
        )
        del frame, payload
        self.seen.append((behavior, call_id))
        if behavior == "reject":
            self._reply(
                {
                    "type": "error",
                    "call_id": call_id,
                    "delivery_state": "not_sent",
                    "message": "Rejected by the owner",
                }
            )
            return
        self._reply({"type": "accepted", "call_id": call_id})
        if operation == "inference":
            self._reply(
                {
                    "type": "event",
                    "call_id": call_id,
                    "event": "llm.chunk",
                    "payload": {"content": "partial"},
                }
            )
        if behavior == "drop":
            self.incoming.put_nowait(None)
        elif behavior == "flood":
            # More progress than the requester queues for one call.
            for _ in range(forwarding.BRIDGE_EVENT_QUEUE_SIZE + 10):
                self._reply(
                    {
                        "type": "event",
                        "call_id": call_id,
                        "event": "tool.output",
                        "payload": {"chunk": "x", "stream": "stdout"},
                    }
                )
        elif behavior in {"stream-error", "stream-done"}:
            # The executor's last stream item, then the owner's result frame.
            last = (
                {"error": "provider failed", "mid_stream_failure": True}
                if behavior == "stream-error"
                else {"done": True, "finish_reason": "stop"}
            )
            self._reply(
                {"type": "event", "call_id": call_id, "event": "llm.chunk", "payload": last}
            )
            self._reply({"type": "result", "call_id": call_id, "result": {}})
        elif behavior == "big":
            self._reply_chunked(call_id, {"blob": "y" * _RESULT_BYTES})
        elif behavior == "ok":
            result: dict[str, Any] = {"ok": True}
            if operation == "tool":
                result = {"output": "ok", "is_error": False}
            elif operation == "inference":
                result = {}
            self._reply({"type": "result", "call_id": call_id, "result": result})

    def _reply_chunked(self, call_id: str, result: dict[str, Any]) -> None:
        data = json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(data).hexdigest()
        count = math.ceil(len(data) / _CHUNK_BYTES)
        self._reply(
            {
                "type": "result_start",
                "call_id": call_id,
                "sequence": 0,
                "chunk_count": count,
                "byte_length": len(data),
                "sha256": digest,
                "encoding": "base64",
                "serialization": "canonical-json-v1",
            }
        )
        for sequence in range(count):
            self._reply(
                {
                    "type": "result_chunk",
                    "call_id": call_id,
                    "sequence": sequence,
                    "payload": base64.b64encode(
                        data[sequence * _CHUNK_BYTES : (sequence + 1) * _CHUNK_BYTES]
                    ).decode(),
                }
            )
        self._reply(
            {
                "type": "result_end",
                "call_id": call_id,
                "chunk_count": count,
                "byte_length": len(data),
                "sha256": digest,
            }
        )

    async def recv(self) -> str:
        value = await self.incoming.get()
        assert value is not None
        return value

    def __aiter__(self) -> _Owner:
        return self

    async def __anext__(self) -> str:
        value = await self.incoming.get()
        if value is None:
            raise StopAsyncIteration
        return value

    async def close(self) -> None:
        self.incoming.put_nowait(None)


def _blob(size: int = _REQUEST_BYTES) -> str:
    return secrets.token_hex(size // 2)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def _delivery_state(call: Awaitable[Any]) -> str:
    try:
        await call
    except ForwardedDeliveryError as exc:
        return str(exc.delivery_state)
    raise AssertionError("Expected a delivery error")


async def _cancel_again(task: asyncio.Task[Any]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    raise AssertionError("Expected the call to end cancelled")


@pytest.mark.asyncio
async def test_forwarded_calls_leave_no_request_slot_or_send_lock_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holds: dict[str, asyncio.Event] = {}
    owners: list[_Owner] = []

    async def connect(*_args: Any, **_kwargs: Any) -> _Owner:
        owners.append(_Owner(holds))
        return owners[-1]

    monkeypatch.setattr(forwarding, "connect", connect)
    connection = ForwardedExecutorConnection(
        executor_id="exec-1",
        capabilities=ExecutorCapabilities(inference=True),
        owner_id="controller-b:boot-b",
        epoch=7,
        owner_internal_url="http://controller-b:8000",
        requester_owner_id="controller-a:boot-a",
        auth_provider=SimpleNamespace(sign_controller_jwt=lambda *_args: "jwt"),
    )

    def seen(behavior: str) -> int:
        return sum(item[0] == behavior for owner in owners for item in owner.seen)

    def blocked(kind: str) -> int:
        return sum(owner.blocked[kind] for owner in owners)

    async def assert_idle(outcome: str) -> None:
        # Cleanup writes run on the connection; wait until they are done.
        await _until(lambda: not connection._send_lock.locked() and blocked("cancel") == 0)
        await asyncio.sleep(0.02)
        assert connection.pending_call_count == 0, f"{outcome}: admission slot still taken"
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - baseline
        assert retained < 256 * 1024, f"{outcome}: {retained} bytes retained while idle"

    async def stream(model: str, received: list[dict[str, Any]]) -> None:
        async for chunk in connection.llm_complete_stream(
            secrets.token_hex(8), [{"role": "user", "content": _blob()}], model
        ):
            received.append(chunk)

    # Warm-up: lazy imports on the call and cancel paths stay outside the measurement.
    assert await connection.rpc_call("ok", {}, timeout=5) == {"ok": True}
    assert await _delivery_state(connection.rpc_call("slow", {}, timeout=0.01)) == (
        "accepted_unknown"
    )
    await _until(lambda: seen("cancel") == 1)
    gc.collect()
    tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]

        assert await connection.rpc_call("ok", {"blob": _blob()}, timeout=5) == {"ok": True}
        await assert_idle("rpc success")

        state = await _delivery_state(connection.rpc_call("reject", {"blob": _blob()}, timeout=5))
        assert state == "not_sent"
        await assert_idle("owner rejection")

        result = await connection.rpc_call("big", {"blob": _blob()}, timeout=5)
        assert len(result["blob"]) == _RESULT_BYTES
        del result
        await assert_idle("chunked result")

        # An oversized request fails before sending. A caller that keeps the
        # error keeps its own request through the traceback, but no encoding.
        oversized = 3 * _REQUEST_BYTES
        try:
            await connection.rpc_call("ok", {"blob": _blob(oversized)}, timeout=5)
        except ForwardedDeliveryError as exc:
            kept = exc
        assert kept.delivery_state == "not_sent"
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - baseline
        assert retained < 1.5 * oversized, f"oversized request: {retained} bytes retained"
        del kept
        await assert_idle("oversized request")

        state = await _delivery_state(connection.rpc_call("slow", {"blob": _blob()}, timeout=0.05))
        assert state == "accepted_unknown"
        await assert_idle("rpc timeout")

        before = seen("slow")
        call = asyncio.create_task(connection.rpc_call("slow", {"blob": _blob()}, timeout=30))
        await _until(lambda: seen("slow") > before)
        await _cancel_again(call)
        del call
        await assert_idle("rpc cancelled by its caller")

        tool = await connection.tool_execute(
            ToolCall(call_id="tool-ok", name="ok", arguments={"blob": _blob()}),
            timeout_seconds=5,
        )
        assert tool.output == "ok"
        del tool
        await assert_idle("tool success")

        before = seen("slow")
        call = asyncio.create_task(
            connection.tool_execute(
                ToolCall(call_id="tool-slow", name="slow", arguments={"blob": _blob()}),
                timeout_seconds=30,
            )
        )
        await _until(lambda: seen("slow") > before)
        await _cancel_again(call)
        del call
        await assert_idle("tool cancelled by its caller")

        received: list[dict[str, Any]] = []
        await stream("ok", received)
        assert received == [{"content": "partial"}]
        await assert_idle("inference success")

        received = []
        consumer = asyncio.create_task(stream("slow", received))
        await _until(lambda: bool(received))
        await _cancel_again(consumer)
        del consumer
        await assert_idle("inference cancelled by its consumer")

        state = await _delivery_state(connection.rpc_call("drop", {"blob": _blob()}, timeout=5))
        assert state == "accepted_unknown"
        await assert_idle("owner disconnect")

        # Cancelled while the call frame is still being written, then cancelled
        # again while the cleanup cancel frame is blocked on the socket.
        holds["call"] = asyncio.Event()
        holds["cancel"] = asyncio.Event()
        call = asyncio.create_task(connection.rpc_call("ok", {"blob": _blob()}, timeout=30))
        await _until(lambda: blocked("call") == 1)
        call.cancel()
        await _until(lambda: blocked("cancel") == 1)
        await _cancel_again(call)
        del call
        holds.pop("call").set()
        holds.pop("cancel").set()
        await assert_idle("submission cancelled twice")

        # An inference consumer cancelled twice while its cleanup write blocks.
        holds["cancel"] = asyncio.Event()
        received = []
        consumer = asyncio.create_task(stream("slow", received))
        await _until(lambda: bool(received))
        consumer.cancel()
        await _until(lambda: blocked("cancel") == 1)
        await _cancel_again(consumer)
        del consumer
        holds.pop("cancel").set()
        await assert_idle("inference cancelled twice")

        # The bridge still admits and completes calls.
        assert await connection.rpc_call("ok", {}, timeout=5) == {"ok": True}
        await assert_idle("follow-up call")

        # A cleanup write that never finishes belongs to the connection, so
        # closing it stops the write and frees the send lock.
        holds["call"] = asyncio.Event()
        holds["cancel"] = asyncio.Event()
        call = asyncio.create_task(connection.rpc_call("ok", {"blob": _blob()}, timeout=30))
        await _until(lambda: blocked("call") == 1)
        call.cancel()
        await _until(lambda: blocked("cancel") == 1)
        await _cancel_again(call)
        del call
        async with asyncio.timeout(5):
            await connection.close()
        assert not connection._send_lock.locked()
        assert blocked("cancel") == 0
    finally:
        tracemalloc.stop()
        for hold in holds.values():
            hold.set()
        await connection.close()


class _StallingOwner:
    """Real WebSocket owner whose first connections stop reading after the open.

    Frames then back up through both socket buffers into the requester's
    transport, and its writes block as they would on a congested link.
    """

    def __init__(self, capabilities: list[str], stalled: int) -> None:
        self.capabilities = capabilities
        self.stalled = stalled
        self.url = ""
        self.accepted = 0
        self.release = asyncio.Event()
        # Requester-side connections, in connection order.
        self.requester_sockets: list[Any] = []

    async def handle(self, ws: ServerConnection) -> None:
        index = self.accepted
        self.accepted += 1
        opening = json.loads(await ws.recv())
        await ws.send(
            json.dumps(
                {
                    "type": "opened",
                    "owner_id": opening["target_owner_id"],
                    "epoch": opening["target_epoch"],
                    "protocol_version": 2,
                    "capabilities": self.capabilities,
                    "negotiated_capabilities": sorted(self.capabilities),
                }
            )
        )
        if index < self.stalled:
            ws.transport.pause_reading()
            await self.release.wait()
            # A paused reader would not notice the requester going away.
            ws.transport.abort()
            return
        async for raw in ws:
            frame = json.loads(raw)
            if frame["type"] == "call":
                await ws.send(json.dumps({"type": "accepted", "call_id": frame["call_id"]}))
                await ws.send(
                    json.dumps(
                        {"type": "result", "call_id": frame["call_id"], "result": {"ok": True}}
                    )
                )


@contextlib.asynccontextmanager
async def _stalling_owner(
    monkeypatch: pytest.MonkeyPatch, capabilities: list[str], *, stalled: int = 1
) -> AsyncIterator[_StallingOwner]:
    owner = _StallingOwner(capabilities, stalled)
    small_buffer = 16 * 1024
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, small_buffer)
    listener.bind(("127.0.0.1", 0))
    address = listener.getsockname()
    owner.url = f"http://127.0.0.1:{address[1]}"
    real_connect = forwarding.connect

    async def connect(uri: str, **kwargs: Any) -> Any:
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, small_buffer)
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, address)
        ws = await real_connect(uri, sock=sock, **kwargs)
        owner.requester_sockets.append(ws)
        return ws

    monkeypatch.setattr(forwarding, "connect", connect)
    async with serve(owner.handle, sock=listener):
        try:
            yield owner
        finally:
            owner.release.set()


def _connection(url: str) -> ForwardedExecutorConnection:
    return ForwardedExecutorConnection(
        executor_id="exec-1",
        capabilities=ExecutorCapabilities(inference=True),
        owner_id="controller-b:boot-b",
        epoch=7,
        owner_internal_url=url,
        requester_owner_id="controller-a:boot-a",
        auth_provider=SimpleNamespace(sign_controller_jwt=lambda *_args: "jwt"),
    )


@pytest.mark.asyncio
async def test_stalled_cleanup_write_drops_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(forwarding, "BRIDGE_SEND_TIMEOUT_SECONDS", 1.0)
    async with _stalling_owner(monkeypatch, ["result_chunks_v1", "program_rpc_v1"]) as owner:
        connection = _connection(owner.url)
        try:
            calls = [
                asyncio.create_task(
                    connection.rpc_call("ok", {"blob": _blob(600 * 1024)}, timeout=60)
                )
                for _ in range(4)
            ]
            await _until(lambda: bool(owner.requester_sockets))
            stalled = owner.requester_sockets[0]
            # The owner stopped reading, so a call frame is stuck in the transport.
            await _until(lambda: stalled.transport.get_write_buffer_size() > 256 * 1024)
            for call in calls:
                call.cancel()
            outcomes = await asyncio.gather(*calls, return_exceptions=True)
            # The callers left before any write deadline passed.
            assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
            assert connection.pending_call_count == 0
            # Their cancel frames queue behind the stuck data, and the first one
            # that misses the deadline drops the connection.
            await _until(
                lambda: (
                    stalled.transport.is_closing()
                    and not connection.connected
                    and not connection._send_lock.locked()
                )
            )
            # An unrelated call reconnects and completes.
            async with asyncio.timeout(5):
                assert await connection.rpc_call("ok", {}, timeout=5) == {"ok": True}
            assert len(owner.requester_sockets) == 2
        finally:
            await connection.close()


@pytest.mark.asyncio
async def test_chunked_requests_leave_no_request_slot_or_lock_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holds: dict[str, asyncio.Event] = {}
    owners: list[_Owner] = []
    behaviors: list[str] = []
    request_bytes = 3 * 1024 * 1024 // 2

    async def connect(*_args: Any, **_kwargs: Any) -> _Owner:
        owners.append(_Owner(holds, chunked_behaviors=behaviors))
        return owners[-1]

    monkeypatch.setattr(forwarding, "connect", connect)
    connection = _connection("http://controller-b:8000")

    def sent(kind: str) -> int:
        return sum(item[0] == kind for owner in owners for item in owner.seen)

    def blocked(kind: str) -> int:
        return sum(owner.blocked[kind] for owner in owners)

    def expect(behavior: str) -> None:
        behaviors.append(behavior)

    async def assert_idle(outcome: str) -> None:
        await _until(
            lambda: (
                not connection._send_lock.locked()
                and not connection._request_transfer_lock.locked()
                and blocked("cancel") == 0
            )
        )
        await asyncio.sleep(0.02)
        assert connection.pending_call_count == 0, f"{outcome}: admission slot still taken"
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - baseline
        assert retained < 256 * 1024, f"{outcome}: {retained} bytes retained while idle"

    def large_call(timeout: float = 30) -> Awaitable[dict[str, Any]]:
        return connection.rpc_call("big-request", {"blob": _blob(request_bytes)}, timeout=timeout)

    # Warm-up outside the measurement.
    assert await connection.rpc_call("ok", {}, timeout=5) == {"ok": True}
    expect("ok")
    assert await large_call() == {"ok": True}
    gc.collect()
    tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]

        expect("ok")
        assert await large_call() == {"ok": True}
        await assert_idle("chunked success")

        expect("reject")
        assert await _delivery_state(large_call()) == "not_sent"
        await assert_idle("chunked request rejected at start")

        # Cancelled mid-transfer, then again while the cleanup cancel is blocked.
        holds["call_chunk"] = asyncio.Event()
        holds["cancel"] = asyncio.Event()
        call = asyncio.create_task(large_call())
        await _until(lambda: blocked("call_chunk") == 1)
        call.cancel()
        await _until(lambda: blocked("cancel") == 1)
        await _cancel_again(call)
        del call
        holds.pop("call_chunk").set()
        holds.pop("cancel").set()
        await assert_idle("chunked request cancelled twice mid-transfer")

        # The owner disconnects mid-transfer: not delivered.
        holds["call_chunk"] = asyncio.Event()
        call = asyncio.create_task(large_call())
        await _until(lambda: blocked("call_chunk") == 1)
        owners[-1].incoming.put_nowait(None)
        await asyncio.sleep(0.02)
        holds.pop("call_chunk").set()
        assert await _delivery_state(call) == "not_sent"
        del call
        await assert_idle("disconnect mid-transfer")

        # Lost after call_end: possibly dispatched.
        expect("drop")
        call = asyncio.create_task(large_call())
        await _until(lambda: sent("drop") == 1)
        owners[-1].incoming.put_nowait(None)
        assert await _delivery_state(call) == "accepted_unknown"
        del call
        await assert_idle("disconnect after call_end")

        # Above the chunked limit: rejected before sending, keeping only its size.
        monkeypatch.setattr(forwarding, "BRIDGE_CHUNKED_MAX_BYTES", request_bytes // 2)
        try:
            await large_call()
        except ForwardedDeliveryError as exc:
            kept = exc
        assert kept.code == "executor_request_too_large"
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - baseline
        assert retained < 1.5 * request_bytes, f"oversized request: {retained} bytes retained"
        del kept
        monkeypatch.undo()
        monkeypatch.setattr(forwarding, "connect", connect)
        await assert_idle("chunked request above the limit")

        expect("ok")
        assert await large_call() == {"ok": True}
        await assert_idle("follow-up chunked call")
    finally:
        tracemalloc.stop()
        for hold in holds.values():
            hold.set()
        await connection.close()


_CHUNKED_CAPABILITIES = ["result_chunks_v1", "program_rpc_v1", "request_chunks_v1"]


@pytest.mark.asyncio
async def test_stalled_chunk_write_is_not_sent_and_frees_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(forwarding, "BRIDGE_SEND_TIMEOUT_SECONDS", 0.5)
    request_bytes = 8 * 1024 * 1024
    async with _stalling_owner(monkeypatch, _CHUNKED_CAPABILITIES) as owner:
        connection = _connection(owner.url)
        gc.collect()
        tracemalloc.start()
        try:
            baseline = tracemalloc.get_traced_memory()[0]
            # The owner stops reading after the open, so a chunk write stalls.
            state = await asyncio.wait_for(
                _delivery_state(
                    connection.rpc_call("ok", {"blob": _blob(request_bytes)}, timeout=60)
                ),
                timeout=5,
            )
            assert state == "not_sent"
            assert owner.requester_sockets[0].transport.is_closing()
            assert connection.pending_call_count == 0
            assert not connection._send_lock.locked()
            assert not connection._request_transfer_lock.locked()
            # asyncio releases the cancelled write's frames on its next turns.
            await asyncio.sleep(0.05)
            gc.collect()
            retained = tracemalloc.get_traced_memory()[0] - baseline
            assert retained < 1024 * 1024, f"{retained} bytes retained after the transfer"
        finally:
            tracemalloc.stop()
            await connection.close()


@pytest.mark.asyncio
async def test_stalled_call_end_write_is_accepted_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(forwarding, "BRIDGE_SEND_TIMEOUT_SECONDS", 0.3)
    owners: list[_Owner] = []
    behaviors: list[str] = []

    async def connect(*_args: Any, **_kwargs: Any) -> _Owner:
        # Every chunk reaches the first owner; its final frame write never completes.
        stall = frozenset() if owners else frozenset({"call_end"})
        owners.append(_Owner({}, chunked_behaviors=behaviors, stall=stall))
        return owners[-1]

    monkeypatch.setattr(forwarding, "connect", connect)
    connection = _connection("http://controller-b:8000")
    try:
        state = await asyncio.wait_for(
            _delivery_state(
                connection.rpc_call("big-request", {"blob": _blob(3 * 1024 * 1024 // 2)}, 30)
            ),
            timeout=5,
        )
        # The owner may already have dispatched the request it received.
        assert state == "accepted_unknown"
        assert owners[0].aborted.is_set()
        assert connection.pending_call_count == 0
        assert not connection._send_lock.locked()
        assert not connection._request_transfer_lock.locked()
        # The dropped connection is replaced on the next call.
        await _until(lambda: not connection.connected)
        assert await connection.rpc_call("ok", {}, timeout=5) == {"ok": True}
        assert len(owners) == 2
    finally:
        await connection.close()


class _Bridge:
    """A requester connection whose every socket is a new ``_Owner``.

    Owners share the write holds and the chunked behaviors; ``stall`` applies to
    the first socket only.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        behaviors: list[str] | None = None,
        stall: frozenset[str] = frozenset(),
    ) -> None:
        self.holds: dict[str, asyncio.Event] = {}
        self.owners: list[_Owner] = []
        self.behaviors = behaviors

        async def connect(*_args: Any, **_kwargs: Any) -> _Owner:
            owner = _Owner(
                self.holds,
                chunked_behaviors=self.behaviors,
                stall=frozenset() if self.owners else stall,
            )
            self.owners.append(owner)
            return owner

        monkeypatch.setattr(forwarding, "connect", connect)
        self.connection = _connection("http://controller-b:8000")

    def seen(self, kind: str) -> list[str]:
        """Call IDs of frames of one kind (or call behavior) the owners received."""

        return [call_id for owner in self.owners for seen, call_id in owner.seen if seen == kind]

    def blocked(self, kind: str) -> int:
        return sum(owner.blocked[kind] for owner in self.owners)

    def release(self) -> None:
        for hold in self.holds.values():
            hold.set()


class _Fence:
    """A dispatch fence that waits until released."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def __call__(self, _executor_id: str, _executor_instance_id: str | None) -> None:
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def _outcome(call: Awaitable[Any]) -> str:
    try:
        await call
    except asyncio.CancelledError:
        return "cancelled"
    except ForwardedDeliveryError as exc:
        return str(exc.delivery_state)
    return "completed"


_CHUNKED_REQUEST_BYTES = 3 * 1024 * 1024 // 2


@pytest.mark.asyncio
async def test_fence_wait_ends_on_disconnect_and_nothing_reaches_the_new_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _Bridge(monkeypatch)
    connection = bridge.connection
    fence = _Fence()
    try:
        fenced = asyncio.create_task(
            connection.rpc_call("victim", {}, timeout=30, before_send=fence)
        )
        await asyncio.wait_for(fence.entered.wait(), 5)
        # The owner drops the bridge while the call waits for its dispatch fence.
        bridge.owners[0].incoming.put_nowait(None)
        await _until(lambda: not connection.connected)
        # An unrelated call opens a replacement socket and completes.
        assert await asyncio.wait_for(connection.rpc_call("ok", {}, timeout=5), 2) == {"ok": True}
        assert len(bridge.owners) == 2
        # The fenced call learns it was not delivered without waiting for its fence.
        assert await asyncio.wait_for(_outcome(fenced), 1) == "not_sent"
        assert fence.cancelled
        fence.release.set()
        await asyncio.sleep(0.05)
        assert bridge.seen("victim") == []
        assert connection.pending_call_count == 0
    finally:
        fence.release.set()
        await connection.close()


@pytest.mark.asyncio
async def test_cancel_storms_keep_cleanup_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forwarding, "BRIDGE_MAX_PENDING_CLEANUPS", 4)
    bridge = _Bridge(monkeypatch)
    connection = bridge.connection
    fence = _Fence()
    try:
        # A call waiting in its dispatch fence holds the send lock.
        holder = asyncio.create_task(connection.rpc_call("ok", {}, timeout=30, before_send=fence))
        await asyncio.wait_for(fence.entered.wait(), 5)
        tasks_before = len(asyncio.all_tasks())
        for _wave in range(3):
            storm = [
                asyncio.create_task(connection.rpc_call("storm", {}, timeout=30))
                for _ in range(100)
            ]
            await _until(lambda: connection.pending_call_count == 101)
            for call in storm:
                call.cancel()
            await asyncio.gather(*storm, return_exceptions=True)
            # None of them wrote a frame, so none leaves a cleanup behind.
            assert len(asyncio.all_tasks()) <= tasks_before
        fence.release.set()
        assert await asyncio.wait_for(holder, 5) == {"ok": True}
        await asyncio.sleep(0.05)
        assert bridge.seen("storm") == []
        assert bridge.seen("cancel") == []

        # Written calls abandoned while no cancel frame can be written fill the
        # bounded cleanup queue, which retires the transport instead of growing.
        bridge.holds["cancel"] = asyncio.Event()
        written = [
            asyncio.create_task(connection.rpc_call("slow", {}, timeout=30)) for _ in range(8)
        ]
        await _until(lambda: len(bridge.seen("slow")) == 8)
        tasks_before = len(asyncio.all_tasks())
        for call in written:
            call.cancel()
        await asyncio.gather(*written, return_exceptions=True)
        await _until(bridge.owners[0].aborted.is_set)
        assert len(asyncio.all_tasks()) <= tasks_before
        assert connection.pending_call_count == 0
        bridge.release()
        assert await connection.rpc_call("ok", {}, timeout=5) == {"ok": True}
        assert len(bridge.owners) == 2
    finally:
        fence.release.set()
        bridge.release()
        await connection.close()


@pytest.mark.asyncio
async def test_owner_not_sent_during_final_fence_returns_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _Bridge(monkeypatch, behaviors=["slow"])
    connection = bridge.connection
    fence = _Fence()
    assert await connection.rpc_call("ok", {}, timeout=5) == {"ok": True}
    gc.collect()
    tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        call = asyncio.create_task(
            connection.rpc_call(
                "big", {"blob": _blob(2 * _CHUNKED_REQUEST_BYTES)}, timeout=30, before_send=fence
            )
        )
        await asyncio.wait_for(fence.entered.wait(), 5)
        # Every chunk is out; the owner gives up on the assembly and says so.
        [call_id] = bridge.seen("call_start")
        bridge.owners[0]._reply(
            {
                "type": "error",
                "call_id": call_id,
                "delivery_state": "not_sent",
                "code": "protocol_error",
                "message": "Forwarded request chunk assembly timed out",
            }
        )
        assert await asyncio.wait_for(_outcome(call), 1) == "not_sent"
        del call
        assert fence.cancelled
        assert connection.pending_call_count == 0
        assert not connection._send_lock.locked()
        assert not connection._request_transfer_lock.locked()
        await asyncio.sleep(0.05)
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - baseline
        assert retained < 256 * 1024, f"{retained} bytes retained after the owner's reply"
        # No call_end was written, and the owner's own reply needs no cancel.
        assert bridge.behaviors == ["slow"]
        assert bridge.seen("cancel") == []
    finally:
        tracemalloc.stop()
        fence.release.set()
        await connection.close()


# Inventory rows (see the requester submission inventory): where the call
# waits, what interrupts it, its outcome, cancel frames the owner gets for it,
# and whether the requester retired the transport.
_INVENTORY_CASES = [
    ("A3", "transfer_lock", "cancel", "cancelled", 0, False),
    ("A3", "transfer_lock", "disconnect", "not_sent", 0, False),
    ("A5", "send_lock", "cancel", "cancelled", 0, False),
    ("A5", "send_lock", "disconnect", "not_sent", 0, False),
    ("A6", "fence", "cancel", "cancelled", 0, False),
    ("A6", "fence", "disconnect", "not_sent", 0, False),
    ("A6", "fence", "deadline", "not_sent", 0, False),
    ("A6", "end_fence", "cancel", "cancelled", 1, False),
    ("A6", "end_fence", "disconnect", "not_sent", 0, False),
    ("A6", "end_fence", "owner_not_sent", "not_sent", 0, False),
    ("A6", "end_fence", "deadline", "not_sent", 1, False),
    ("A8", "chunk_write", "cancel", "cancelled", 1, False),
    ("A8", "chunk_write", "disconnect", "not_sent", 0, False),
    ("A8", "chunk_write", "owner_not_sent", "not_sent", 0, False),
    ("A8", "chunk_write", "deadline", "not_sent", 0, True),
    ("A9", "call_write", "cancel", "cancelled", 1, False),
    ("A9", "call_write", "disconnect", "accepted_unknown", 0, False),
    ("A9", "call_write", "deadline", "accepted_unknown", 0, True),
    ("A9", "end_write", "cancel", "cancelled", 1, False),
    ("A9", "end_write", "disconnect", "accepted_unknown", 0, False),
    ("A9", "end_write", "owner_not_sent", "not_sent", 0, False),
    ("A9", "end_write", "deadline", "accepted_unknown", 0, True),
    ("B1", "result_wait", "cancel", "cancelled", 1, False),
    ("B1", "result_wait", "disconnect", "accepted_unknown", 0, False),
    ("B1", "result_wait", "owner_not_sent", "not_sent", 0, False),
]
_CHUNKED_BLOCKS = {"transfer_lock", "end_fence", "chunk_write", "end_write"}
_WRITE_HOLDS = {
    "call_write": "call",
    "chunk_write": "call_chunk",
    "end_write": "call_end",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "block", "interrupt", "outcome", "cancels", "retired"),
    [pytest.param(*case, id="-".join(case[:3])) for case in _INVENTORY_CASES],
)
async def test_submission_waits_follow_the_inventory(
    monkeypatch: pytest.MonkeyPatch,
    row: str,
    block: str,
    interrupt: str,
    outcome: str,
    cancels: int,
    retired: bool,
) -> None:
    del row
    if interrupt == "deadline":
        monkeypatch.setattr(forwarding, "BRIDGE_SEND_TIMEOUT_SECONDS", 0.3)
    hold = _WRITE_HOLDS.get(block)
    stall = frozenset({hold}) if hold is not None and interrupt == "deadline" else frozenset()
    blocker_behavior = ["ok"] if block == "transfer_lock" else []
    bridge = _Bridge(monkeypatch, behaviors=[*blocker_behavior, "slow", "slow"], stall=stall)
    connection = bridge.connection
    chunked = block in _CHUNKED_BLOCKS
    params = {"blob": _blob(_CHUNKED_REQUEST_BYTES)} if chunked else {}
    blocker_fence = _Fence()
    victim_fence = _Fence()
    blocker: asyncio.Task[Any] | None = None
    try:
        if block in {"send_lock", "transfer_lock"}:
            # Another call holds the lock while it waits in its dispatch fence.
            blocker_params = {"blob": _blob(_CHUNKED_REQUEST_BYTES)} if chunked else {}
            blocker = asyncio.create_task(
                connection.rpc_call("ok", blocker_params, timeout=30, before_send=blocker_fence)
            )
            await asyncio.wait_for(blocker_fence.entered.wait(), 5)
        if hold is not None and not stall:
            bridge.holds[hold] = asyncio.Event()
        fenced = block in {"fence", "end_fence"}
        victim = asyncio.create_task(
            connection.rpc_call(
                "victim", params, timeout=30, before_send=victim_fence if fenced else None
            )
        )
        if fenced:
            await asyncio.wait_for(victim_fence.entered.wait(), 5)
        elif hold is not None and not stall:
            await _until(lambda: bridge.blocked(hold) == 1)
        elif block == "result_wait":
            await _until(lambda: len(bridge.seen("victim")) == 1)
        elif blocker is not None:
            await _until(lambda: connection.pending_call_count == 2)
            await asyncio.sleep(0.01)

        if interrupt == "cancel":
            victim.cancel()
        elif interrupt == "disconnect":
            bridge.owners[0].incoming.put_nowait(None)
        elif interrupt == "owner_not_sent":
            [call_id] = bridge.seen("call_start") or bridge.seen("victim")
            bridge.owners[0]._reply(
                {
                    "type": "error",
                    "call_id": call_id,
                    "delivery_state": "not_sent",
                    "message": "Forwarded request was not dispatched",
                }
            )
        assert await asyncio.wait_for(_outcome(victim), 2) == outcome

        # Release everything else; nothing more may be written for the victim.
        bridge.release()
        blocker_fence.release.set()
        victim_fence.release.set()
        if blocker is not None:
            await asyncio.wait_for(_outcome(blocker), 5)
        await asyncio.sleep(0.1)
        assert connection.pending_call_count == 0
        assert not connection._send_lock.locked()
        assert not connection._request_transfer_lock.locked()
        assert len(bridge.seen("cancel")) == cancels
        assert bridge.owners[0].aborted.is_set() is retired
        if block != "result_wait":
            # The victim never got a frame the owner could dispatch.
            assert bridge.seen("victim") == []
            assert bridge.seen("slow") == []
    finally:
        bridge.release()
        blocker_fence.release.set()
        victim_fence.release.set()
        await connection.close()


class _DurableTaskFence:
    """Stands in for a durable task's execution fence; its task is still running."""

    def __init__(self) -> None:
        async def get(*_args: Any) -> Any:
            return SimpleNamespace(status="running")

        @contextlib.asynccontextmanager
        async def session() -> AsyncIterator[Any]:
            yield SimpleNamespace(get=get)

        self.store = SimpleNamespace(_session_factory=session)
        self.claim = SimpleNamespace(task_id="task-1")


@pytest.mark.asyncio
async def test_receiver_cleanup_runs_in_the_durable_call_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # C2: cleanup the receive loop starts must use the call's own context.
    from cognis.core.task_execution import bind_task_execution_fence, reset_task_execution_fence

    bridge = _Bridge(monkeypatch)
    connection = bridge.connection
    try:
        # An interactive call opens the bridge, so the receive loop runs in its context.
        assert await connection.rpc_call("ok", {}, timeout=5) == {"ok": True}
        token = bind_task_execution_fence(_DurableTaskFence())  # type: ignore[arg-type]
        try:
            durable = asyncio.create_task(
                connection.tool_execute(
                    ToolCall(call_id="durable", name="flood", arguments={}), timeout_seconds=30
                )
            )
        finally:
            reset_task_execution_fence(token)
        assert await asyncio.wait_for(_outcome(durable), 5) == "accepted_unknown"
        await asyncio.sleep(0.1)
        # The durable task's check preserved its accepted work: no cancel was sent.
        assert bridge.seen("cancel") == []
        assert connection.pending_call_count == 0
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_abandoned_call_gets_a_single_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    # C1: one cleanup entry per call, whatever started it.
    bridge = _Bridge(monkeypatch)
    connection = bridge.connection
    try:
        call = asyncio.create_task(
            connection.tool_execute(
                ToolCall(call_id="tool-1", name="slow", arguments={}), timeout_seconds=30
            )
        )
        await _until(lambda: len(bridge.seen("slow")) == 1)
        # An explicit cancel and the caller's own unwinding both end the call.
        await connection.cancel_call("tool-1")
        assert await asyncio.wait_for(_outcome(call), 5) == "cancelled"
        await asyncio.sleep(0.1)
        assert len(bridge.seen("cancel")) == 1
        # A call the owner already answered gets no cancel at all.
        assert await _delivery_state(connection.rpc_call("reject", {}, timeout=5)) == "not_sent"
        await asyncio.sleep(0.05)
        assert len(bridge.seen("cancel")) == 1
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_inference_timeout_frees_the_slot_before_the_error_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # B6/B7: the slot is free while the consumer still holds the generator.
    monkeypatch.setattr(forwarding, "BRIDGE_INFERENCE_EVENT_TIMEOUT_SECONDS", 0.2)
    bridge = _Bridge(monkeypatch)
    connection = bridge.connection
    stream = connection.llm_complete_stream(secrets.token_hex(8), [], "slow")
    try:
        assert await anext(stream) == {"content": "partial"}
        terminal = await asyncio.wait_for(anext(stream), 5)
        assert terminal["error"] == "Forwarded inference timed out"
        # The consumer has not closed the generator.
        assert connection.pending_call_count == 0
        await _until(lambda: len(bridge.seen("cancel")) == 1)
    finally:
        await stream.aclose()
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stalled", "outcome", "retired"),
    [
        pytest.param("call_chunk", "not_sent", True, id="chunk-write-in-flight"),
        pytest.param("fences", "not_sent", False, id="queued-fences"),
        pytest.param("call_end", "accepted_unknown", True, id="call-end-in-flight"),
    ],
)
async def test_chunked_transfer_has_one_deadline(
    monkeypatch: pytest.MonkeyPatch, stalled: str, outcome: str, retired: bool
) -> None:
    # A3: a whole transfer ends at one deadline counted from its transfer lock,
    # well before any single write or fence reaches its own deadline.
    monkeypatch.setattr(forwarding, "BRIDGE_ASSEMBLY_TIMEOUT_SECONDS", 0.6)
    monkeypatch.setattr(forwarding, "BRIDGE_SEND_TIMEOUT_SECONDS", 5.0)
    bridge = _Bridge(monkeypatch, behaviors=["slow"])
    connection = bridge.connection
    others: list[asyncio.Task[Any]] = []
    try:
        if stalled == "fences":
            # Single calls take turns holding the send lock in their fences,
            # each within its own deadline, while the transfer waits for it.
            async def slow_fence(_executor_id: str, _instance_id: str | None) -> None:
                await asyncio.sleep(0.35)

            others = [
                asyncio.create_task(
                    connection.rpc_call("ok", {}, timeout=30, before_send=slow_fence)
                )
                for _ in range(4)
            ]
            await _until(lambda: connection.pending_call_count == 4)
        else:
            bridge.holds[stalled] = asyncio.Event()
        started = asyncio.get_running_loop().time()
        state = await asyncio.wait_for(
            _outcome(
                connection.rpc_call("big", {"blob": _blob(_CHUNKED_REQUEST_BYTES)}, timeout=30)
            ),
            5,
        )
        elapsed = asyncio.get_running_loop().time() - started
        assert state == outcome
        assert elapsed < 1.0
        assert bridge.owners[0].aborted.is_set() is retired
        assert not connection._request_transfer_lock.locked()
    finally:
        bridge.release()
        await asyncio.gather(*others, return_exceptions=True)
        await connection.close()


@pytest.mark.asyncio
async def test_bridge_open_has_one_deadline_and_closes_failures_outside_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A2: waiting for another opener counts against the same open deadline, and
    # a failed open does not hold the connect lock while its socket closes.
    # Each call reads the open deadline when it starts opening.
    monkeypatch.setattr(forwarding, "BRIDGE_OPEN_TIMEOUT_SECONDS", 30.0)
    # Bounds the failed socket's close as well.
    monkeypatch.setattr(forwarding, "BRIDGE_SEND_TIMEOUT_SECONDS", 2.0)
    first_open = asyncio.Event()
    release_open = asyncio.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()

    class _HungOpen(_Owner):
        async def recv(self) -> str:
            first_open.set()
            await release_open.wait()
            return json.dumps({"type": "rejected", "message": "Bridge open rejected"})

        async def close(self) -> None:
            close_started.set()
            await release_close.wait()

    sockets: list[_Owner] = []

    async def connect(*_args: Any, **_kwargs: Any) -> _Owner:
        sockets.append(_HungOpen({}) if not sockets else _Owner({}))
        return sockets[-1]

    monkeypatch.setattr(forwarding, "connect", connect)
    connection = _connection("http://controller-b:8000")
    try:
        opener = asyncio.create_task(connection.rpc_call("ok", {}, timeout=30))
        await asyncio.wait_for(first_open.wait(), 5)
        # A call behind the hung handshake ends at its own, shorter deadline
        # while the first opener still holds the connect lock.
        monkeypatch.setattr(forwarding, "BRIDGE_OPEN_TIMEOUT_SECONDS", 0.3)
        waiter = asyncio.create_task(connection.rpc_call("ok", {}, timeout=30))
        assert await asyncio.wait_for(_outcome(waiter), 2) == "not_sent"
        assert not opener.done()
        assert connection._connect_lock.locked()
        # The owner rejects the open. The failed socket closes outside the
        # connect lock, so another call opens a bridge meanwhile.
        release_open.set()
        await asyncio.wait_for(close_started.wait(), 2)
        assert not connection._connect_lock.locked()
        assert await asyncio.wait_for(connection.rpc_call("ok", {}, timeout=5), 1.5) == {"ok": True}
        assert not opener.done()
        # The close is bounded: a socket that does not close is dropped.
        assert await asyncio.wait_for(_outcome(opener), 5) == "not_sent"
        assert sockets[0].aborted.is_set()
    finally:
        release_open.set()
        release_close.set()
        await connection.close()


@pytest.mark.asyncio
async def test_fence_timeout_error_is_the_fence_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # A6: a TimeoutError raised by the dispatch check is not a bridge deadline.
    bridge = _Bridge(monkeypatch)
    connection = bridge.connection

    async def fence(_executor_id: str, _instance_id: str | None) -> None:
        raise TimeoutError("ownership store timed out")

    try:
        with pytest.raises(TimeoutError, match="ownership store timed out"):
            await connection.rpc_call("ok", {}, timeout=5, before_send=fence)
        assert bridge.seen("ok") == []
        assert connection.pending_call_count == 0
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_late_event_loop_does_not_write_call_end_after_the_transfer_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A3: the deadline itself, not its timer, decides whether call_end is written.
    monkeypatch.setattr(forwarding, "BRIDGE_ASSEMBLY_TIMEOUT_SECONDS", 0.3)
    bridge = _Bridge(monkeypatch, behaviors=["slow"])
    connection = bridge.connection

    async def fence(_executor_id: str, _instance_id: str | None) -> None:
        # The event loop stalls past the deadline while the final check runs,
        # so the call resumes before the deadline's timer can fire.
        time.sleep(0.4)  # noqa: ASYNC251

    try:
        state = await asyncio.wait_for(
            _outcome(
                connection.rpc_call(
                    "big", {"blob": _blob(_CHUNKED_REQUEST_BYTES)}, timeout=30, before_send=fence
                )
            ),
            5,
        )
        assert state == "not_sent"
        # The owner never got call_end, so it never dispatched the request.
        assert bridge.behaviors == ["slow"]
        assert bridge.seen("slow") == []
        # Only the partial transfer is cancelled.
        await _until(lambda: len(bridge.seen("cancel")) == 1)
        assert connection.pending_call_count == 0
        assert not connection._request_transfer_lock.locked()
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["deadline", "cancel"])
async def test_close_during_open_closes_the_opening_socket_within_bounds(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    # A2: a socket close() takes from its opener gets the same bounded close.
    monkeypatch.setattr(forwarding, "BRIDGE_SEND_TIMEOUT_SECONDS", 0.3)
    opening = asyncio.Event()
    close_started = asyncio.Event()
    release = asyncio.Event()

    class _HungOpen(_Owner):
        async def recv(self) -> str:
            opening.set()
            await release.wait()
            raise ConnectionResetError("Transport aborted")

        async def close(self) -> None:
            close_started.set()
            await release.wait()

    sockets: list[_Owner] = []

    async def connect(*_args: Any, **_kwargs: Any) -> _Owner:
        sockets.append(_HungOpen({}))
        return sockets[-1]

    monkeypatch.setattr(forwarding, "connect", connect)
    connection = _connection("http://controller-b:8000")
    try:
        opener = asyncio.create_task(connection.rpc_call("ok", {}, timeout=30))
        await asyncio.wait_for(opening.wait(), 5)
        closing = asyncio.create_task(connection.close())
        if ending == "cancel":
            await asyncio.wait_for(close_started.wait(), 2)
            closing.cancel()
        await asyncio.wait_for(asyncio.gather(closing, return_exceptions=True), 2)
        # The socket that never became the bridge is dropped, not left open.
        assert sockets[0].aborted.is_set()
        assert await asyncio.wait_for(_outcome(opener), 2) == "not_sent"
    finally:
        release.set()
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["stream-error", "stream-done"])
async def test_executor_stream_end_frees_the_slot_before_it_is_read(
    monkeypatch: pytest.MonkeyPatch, behavior: str
) -> None:
    # B7: the executor's last stream item is a terminal yield like the timeout.
    bridge = _Bridge(monkeypatch)
    connection = bridge.connection
    stream = connection.llm_complete_stream(secrets.token_hex(8), [], behavior)
    try:
        assert await anext(stream) == {"content": "partial"}
        last = await asyncio.wait_for(anext(stream), 5)
        assert last.get("error") == "provider failed" or last.get("done") is True
        # The consumer stops here without closing the generator.
        assert connection.pending_call_count == 0
        await asyncio.sleep(0.05)
        # The executor finished the call; nothing needs cancelling.
        assert bridge.seen("cancel") == []
    finally:
        await stream.aclose()
        await connection.close()
