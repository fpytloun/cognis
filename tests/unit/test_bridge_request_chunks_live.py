"""Large forwarded inference over a real replica bridge and executor connection."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import litellm
import pytest
import uvicorn
from fastapi import FastAPI, WebSocket
from websockets.asyncio.server import serve

from cognis.api import controller_ws
from cognis.api.controller_ws import handle_controller_executor_websocket
from cognis.core.executor_connection_ownership import ExecutorConnectionOwner
from cognis.executor.inference import InferenceHandler
from cognis.executor.runner import ExecutorRunner
from cognis.models.tool import ExecutorCapabilities, ExecutorConfig
from cognis.providers.executor import forwarding
from cognis.providers.executor.forwarding import (
    ForwardedDeliveryError,
    ForwardedExecutorConnection,
)
from cognis.providers.executor.websocket import WebSocketExecutorConnection
from cognis.store.coordination import Lease
from tests.unit.test_program_bridge_live import _ControllerSocket

_MIB = 1024 * 1024
_EXECUTOR_ID = "exec-live"
_OWNER_ID = "controller-b:boot-b"
_REQUESTER_ID = "controller-a:boot-a"
_EPOCH = 7
# Capabilities advertised by replicas released before request chunking.
_PREVIOUS_CAPABILITIES = ("result_chunks_v1", "program_rpc_v1")
# Executor WebSocket limit (runner max_size) and Cognis' inline attachment limit.
_EXECUTOR_MAX_MESSAGE_BYTES = 32 * _MIB
_MAX_INLINE_REQUEST_BYTES = 28 * _MIB


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _image_data_url(chars: int, seed: str) -> str:
    """Return a PNG data URL of at most ``chars`` and more than ``chars - 4`` characters."""

    prefix = "data:image/png;base64,"
    raw_length = (chars - len(prefix)) // 4 * 3
    pattern = hashlib.sha256(seed.encode()).digest()
    raw = (pattern * (raw_length // len(pattern) + 1))[:raw_length]
    return prefix + base64.b64encode(raw).decode()


def _inference_request(image_urls: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A long chat with Czech text, 60 tools and the given inline images."""

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "Odpovídej věcně a stručně. " * 800}
    ]
    for turn in range(120):
        messages.append(
            {"role": "user", "content": f"Otázka {turn}: " + "Jak pokračuje projekt? " * 150}
        )
        messages.append(
            {
                "role": "assistant",
                "content": f"Odpověď {turn}: " + "Všechno běží podle plánu. " * 150,
            }
        )
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Popiš přiložené obrázky."},
                *({"type": "image_url", "image_url": {"url": url}} for url in image_urls),
            ],
        }
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"tool_{index}",
                "description": "Nástroj pro práci se soubory a daty. " * 20,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Cesta k souboru"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            },
        }
        for index in range(60)
    ]
    return messages, tools


def _owner() -> ExecutorConnectionOwner:
    return ExecutorConnectionOwner(
        executor_id=_EXECUTOR_ID,
        lease=Lease(
            resource_key=f"executor_connection:{_EXECUTOR_ID}",
            owner_id=_OWNER_ID,
            fencing_token=_EPOCH,
            lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        ),
    )


class _QuietServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # Leave the test runner's signal handlers alone.
        yield


@dataclass
class _Cluster:
    """Owner replica serving the bridge for an executor that runs the real runner."""

    owner_url: str
    received: list[dict[str, Any]]
    executor_frame_bytes: list[int]
    bridge_handlers_done: list[asyncio.Event] = field(default_factory=list)

    def requester(self) -> ForwardedExecutorConnection:
        return ForwardedExecutorConnection(
            executor_id=_EXECUTOR_ID,
            capabilities=ExecutorCapabilities(inference=True),
            owner_id=_OWNER_ID,
            epoch=_EPOCH,
            owner_internal_url=self.owner_url,
            requester_owner_id=_REQUESTER_ID,
            auth_provider=SimpleNamespace(sign_controller_jwt=lambda *_args: "controller-jwt"),
        )


@contextlib.asynccontextmanager
async def _cluster(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Cluster]:
    received: list[dict[str, Any]] = []
    executor_frame_bytes: list[int] = []

    async def acompletion(**kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        received.append(kwargs)

        async def stream() -> AsyncIterator[dict[str, Any]]:
            yield {"choices": [{"delta": {"content": "seen"}, "finish_reason": None}]}
            yield {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {}}

        return stream()

    # The executor's LiteLLM backend is real; only the provider call is replaced.
    monkeypatch.setattr(litellm, "acompletion", acompletion)
    physical: asyncio.Future[WebSocketExecutorConnection] = (
        asyncio.get_running_loop().create_future()
    )

    class _RecordingSocket(_ControllerSocket):
        async def send_text(self, text: str) -> None:
            executor_frame_bytes.append(len(text.encode()))
            await super().send_text(text)

    async def executor_endpoint(executor_socket: Any) -> None:
        ready = json.loads(await executor_socket.recv())
        connection = WebSocketExecutorConnection(
            _RecordingSocket(executor_socket),
            _EXECUTOR_ID,
            ExecutorCapabilities(inference=True),
            connection_owner=_owner(),
        )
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
    handlers_done: list[asyncio.Event] = []

    @app.websocket("/api/internal/executor-bridge")
    async def bridge(websocket: WebSocket) -> None:
        done = asyncio.Event()
        handlers_done.append(done)
        try:
            await handle_controller_executor_websocket(websocket)
        finally:
            done.set()

    async with serve(executor_endpoint, "127.0.0.1", 0) as executor_server:
        executor_port = executor_server.sockets[0].getsockname()[1]
        runner = ExecutorRunner(
            ExecutorConfig(
                executor_id="remote",
                controller_url=f"ws://127.0.0.1:{executor_port}",
                controller_token=uuid.uuid4().hex,
            )
        )
        runner._refresh_resource_snapshot = AsyncMock(return_value=None)  # type: ignore[method-assign]
        runner._inference_handler = InferenceHandler()
        serving = asyncio.create_task(runner._connect_and_serve())
        owner_socket = socket.socket()
        owner_socket.bind(("127.0.0.1", 0))
        server = _QuietServer(
            uvicorn.Config(app, lifespan="off", log_level="error", timeout_graceful_shutdown=5)
        )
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
            port = owner_socket.getsockname()[1]
            yield _Cluster(
                owner_url=f"http://127.0.0.1:{port}",
                received=received,
                executor_frame_bytes=executor_frame_bytes,
                bridge_handlers_done=handlers_done,
            )
        finally:
            server.should_exit = True
            await asyncio.gather(owner_task, return_exceptions=True)
            owner_socket.close()
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)
            await runner._program_runtime.close()


async def _infer(
    requester: ForwardedExecutorConnection,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        chunk
        async for chunk in requester.llm_complete_stream(
            uuid.uuid4().hex,
            messages,
            "openai/gpt-4o",
            request_kwargs={"tools": tools},
            backend="litellm",
            backend_metadata={},
        )
    ]


class _SendGate:
    """Hold the requester's socket after it sent ``count`` frames of one type."""

    def __init__(self, requester: ForwardedExecutorConnection, frame_type: str, count: int):
        ws = requester._ws
        assert ws is not None
        original = ws.send
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.sent_types: list[str] = []
        sent = 0

        async def send(message: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal sent
            await original(message, *args, **kwargs)
            self.sent_types.append(json.loads(message).get("type"))
            if json.loads(message).get("type") == frame_type:
                sent += 1
                if sent == count:
                    self.reached.set()
                    await self.release.wait()

        ws.send = send  # type: ignore[method-assign]


def _image_cases() -> list[Any]:
    half = _MAX_INLINE_REQUEST_BYTES // 2
    return [
        pytest.param([5 * _MIB], id="5MiB-image"),
        pytest.param([25 * _MIB], id="25MiB-image"),
        pytest.param([half, _MAX_INLINE_REQUEST_BYTES - half], id="28MiB-request-limit"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("image_sizes", _image_cases())
async def test_large_inline_images_reach_executor_through_replica_bridge(
    monkeypatch: pytest.MonkeyPatch, image_sizes: list[int]
) -> None:
    images = [_image_data_url(size, f"image-{index}") for index, size in enumerate(image_sizes)]
    messages, tools = _inference_request(images)

    async with _cluster(monkeypatch) as cluster:
        requester = cluster.requester()
        try:
            chunks = await asyncio.wait_for(_infer(requester, messages, tools), timeout=120)
        finally:
            await requester.close()

    assert [chunk.get("error") for chunk in chunks] == [None, None]
    assert chunks[0]["content"] == "seen"
    assert chunks[-1]["done"] is True
    assert len(cluster.received) == 1
    delivered = cluster.received[0]
    # The executor's LiteLLM call gets the exact data URLs, prompt and tools.
    assert _digest(delivered["messages"]) == _digest(messages)
    assert _digest(delivered["tools"]) == _digest(tools)
    delivered_urls = [part["image_url"]["url"] for part in delivered["messages"][-1]["content"][1:]]
    assert [len(url) for url in delivered_urls] == [len(url) for url in images]
    assert sum(len(url) for url in images) > sum(image_sizes) - 4 * len(images)
    assert [_digest(url) for url in delivered_urls] == [_digest(url) for url in images]
    # Every message on the executor socket stays below its WebSocket limit.
    assert max(cluster.executor_frame_bytes) < _EXECUTOR_MAX_MESSAGE_BYTES


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_side", ["requester", "owner"])
async def test_mixed_version_bridge_keeps_single_frame_limit(
    monkeypatch: pytest.MonkeyPatch, previous_side: str
) -> None:
    module = forwarding if previous_side == "requester" else controller_ws
    monkeypatch.setattr(module, "BRIDGE_CAPABILITIES", _PREVIOUS_CAPABILITIES)
    small_messages, tools = [{"role": "user", "content": "Ahoj"}], []
    large_messages, _ = _inference_request([_image_data_url(5 * _MIB, "mixed")])

    async with _cluster(monkeypatch) as cluster:
        requester = cluster.requester()
        try:
            with pytest.raises(ForwardedDeliveryError) as rejected:
                await asyncio.wait_for(_infer(requester, large_messages, tools), 30)
            accepted = await asyncio.wait_for(_infer(requester, small_messages, tools), 30)
        finally:
            await requester.close()

    assert str(rejected.value) == "Bridge frame exceeds maximum size"
    assert rejected.value.delivery_state == "not_sent"
    assert accepted[0]["content"] == "seen"
    assert [_digest(item["messages"]) for item in cluster.received] == [_digest(small_messages)]


@pytest.mark.asyncio
async def test_cancel_mid_transfer_frees_owner_assembly(monkeypatch: pytest.MonkeyPatch) -> None:
    # One assembly slot and a long timeout: only an immediate release lets the
    # next request in.
    monkeypatch.setattr(controller_ws, "BRIDGE_MAX_ACTIVE_ASSEMBLIES", 1)
    monkeypatch.setattr(controller_ws, "BRIDGE_ASSEMBLY_TIMEOUT_SECONDS", 300.0)
    cancelled_messages, tools = _inference_request([_image_data_url(25 * _MIB, "cancelled")])
    next_messages, _ = _inference_request([_image_data_url(5 * _MIB, "next")])

    async with _cluster(monkeypatch) as cluster:
        requester = cluster.requester()
        try:
            await requester._ensure_open()
            gate = _SendGate(requester, "call_chunk", 3)
            transfer = asyncio.create_task(_infer(requester, cancelled_messages, tools))
            await asyncio.wait_for(gate.reached.wait(), timeout=30)
            transfer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await transfer
            gate.release.set()
            assert requester.pending_call_count == 0
            # The connection's cleanup worker sends the cancel after the caller left.
            async with asyncio.timeout(5):
                while "cancel" not in gate.sent_types:
                    await asyncio.sleep(0.01)
            following = await asyncio.wait_for(_infer(requester, next_messages, tools), 60)
        finally:
            await requester.close()

    assert following[0]["content"] == "seen"
    assert [_digest(item["messages"]) for item in cluster.received] == [_digest(next_messages)]


@pytest.mark.asyncio
async def test_disconnect_mid_transfer_is_not_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    messages, tools = _inference_request([_image_data_url(25 * _MIB, "disconnect")])

    async with _cluster(monkeypatch) as cluster:
        requester = cluster.requester()
        try:
            await requester._ensure_open()
            gate = _SendGate(requester, "call_chunk", 3)
            transfer = asyncio.create_task(_infer(requester, messages, tools))
            await asyncio.wait_for(gate.reached.wait(), timeout=30)
            ws = requester._ws
            assert ws is not None
            ws.transport.abort()
            gate.release.set()
            outcome = await asyncio.wait_for(transfer, timeout=30)
            await asyncio.wait_for(cluster.bridge_handlers_done[0].wait(), timeout=30)
        finally:
            await requester.close()

    assert outcome == [
        {
            "error": "Controller bridge disconnected",
            "delivery_state": "not_sent",
            "mid_stream_failure": False,
        }
    ]
    assert cluster.received == []
