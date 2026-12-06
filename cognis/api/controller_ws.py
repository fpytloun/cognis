"""Authenticated controller-to-controller executor forwarding bridge."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from cognis import __version__
from cognis import json_codec as json
from cognis.core.executor_connection_ownership import ExecutorConnectionOwner
from cognis.logging import get_logger
from cognis.models.program import ProgramRuntimeBinding, ProgramToolValue
from cognis.models.tool import ToolCall
from cognis.providers.executor.bridge_chunks import (
    BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES,
    BRIDGE_ASSEMBLY_TIMEOUT_SECONDS,
    BRIDGE_CHUNK_BYTES,
    BRIDGE_CHUNK_FRAME_BYTES,
    BRIDGE_CHUNKED_MAX_BYTES,
    BRIDGE_MAX_ACTIVE_ASSEMBLIES,
    BRIDGE_MAX_CHUNKS,
    BridgeChunkError,
    ChunkAssembly,
    canonical_json_bytes,
    capitalized_label,
    chunk_frames,
    decode_canonical_object,
)
from cognis.providers.executor.bridge_limits import (
    BRIDGE_MAX_CALLS,
    BRIDGE_MAX_PROGRAM_RPCS,
    BRIDGE_SEND_TIMEOUT_SECONDS,
)
from cognis.providers.executor.delivery import ExecutorDeliveryError
from cognis.providers.executor.program_rpc import program_rpc_key, program_rpc_key_from_params
from cognis.providers.executor.websocket import EXECUTOR_BRIDGE_FAILURES, ExecutorRPCError

logger = get_logger(__name__)

BRIDGE_MAX_FRAME_BYTES = 1024 * 1024
BRIDGE_MAX_TIMEOUT_SECONDS = 600.0
BRIDGE_MAX_TOOL_TIMEOUT_SECONDS = 3605.0
BRIDGE_FIRST_FRAME_TIMEOUT_SECONDS = 5.0
BRIDGE_PROTOCOL_VERSION = 2
BRIDGE_CAPABILITIES = (
    "result_chunks_v1",
    "program_rpc_v1",
    "request_chunks_v1",
    "program_rpc_chunks_v1",
    "event_chunks_v1",
)
_REQUEST_LABEL = "forwarded request"
_RESULT_LABEL = "bridge result"
_EVENT_LABEL = "bridge event"
_PROGRAM_CALL_LABEL = "nested program call"
_PROGRAM_RESULT_LABEL = "nested program result"
# Tool progress items waiting for the bridge, per call: the bound the executor
# connection keeps for its own progress callbacks.
BRIDGE_PROGRESS_MAX_PENDING = 64


class _BridgeProtocolError(ValueError):
    pass


class _BridgeRetired(Exception):
    """The bridge stopped writing because a write missed its deadline."""


class _FrameTooLarge(ValueError):
    """One bridge frame cannot carry the value; nothing was written."""


def _program_result_key(request_id: str) -> str:
    """Transfer registry key of a nested program result; call IDs never use it."""

    return f"program-result:{request_id}"


class _TransferError(Exception):
    """A chunked transfer was never assembled, so its payload was never used."""

    def __init__(self, message: str, *, code: str = "protocol_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(slots=True, eq=False)
class _InboundTransfer:
    """Receiver state of one chunked transfer until its payload is used or dropped.

    The bytes have exactly one owner at a time: ``assembly.chunks`` while
    assembling, ``data`` once complete, the verification worker while it
    decodes, and the waiting task once the decoded payload is handed over.
    Every hand-over clears the previous owner. Failures are kept as text,
    because an exception traceback would keep the frames holding the bytes
    alive.
    """

    assembly: ChunkAssembly
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    data: bytes | None = None
    error: str | None = None
    # A verification worker holds the bytes and returns the budget when done.
    verifying: bool = False

    def discard(self) -> None:
        """Drop the assembled bytes; the transfer then holds nothing large."""

        self.assembly.chunks.clear()
        self.data = None


def _verify_payload(data: bytes, sha256: str, label: str) -> dict[str, Any] | str:
    """Decode an assembled transfer in a worker thread; a failure returns its text.

    Returning the message instead of raising leaves no traceback that could keep
    ``data`` alive after the worker returns.
    """

    try:
        return decode_canonical_object(data, sha256, label=label)
    except BridgeChunkError as exc:
        return str(exc)


def _bridge_failure_log_data(
    *,
    executor_id: str,
    bridge_call_id: str,
    requester_owner_id: str,
    operation: str,
    delivery_state: str,
    reason: str,
    code: str | None = None,
    executor_instance_id: str | None = None,
) -> dict[str, Any]:
    """Build redaction-safe log fields for one failed bridged operation.

    Tool arguments and results are never included; only identities, the
    operation name, and bounded error categories are recorded so operators
    can attribute bridge failures without leaking session content.
    """

    return {
        "executor_id": executor_id,
        "bridge_call_id": bridge_call_id,
        "requester_owner_id": requester_owner_id,
        "operation": operation,
        "delivery_state": delivery_state,
        "code": code,
        "reason": reason,
        "executor_instance_id": executor_instance_id,
    }


@dataclass(slots=True)
class _BridgeCall:
    task: asyncio.Task[None]
    executor_call_id: str | None = None
    inference_request_id: str | None = None
    accepted: bool = False
    executor_instance_id: str | None = None
    program_binding: ProgramRuntimeBinding | None = None


def _bounded_frame(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Bridge frame must be an object")
    if len(json.dumps(value, separators=(",", ":")).encode()) > BRIDGE_MAX_FRAME_BYTES:
        raise _FrameTooLarge("Bridge frame exceeds maximum size")
    return value


async def handle_controller_executor_websocket(websocket: WebSocket) -> None:
    """Serve one peer-controller bridge bound to one executor owner epoch."""

    await websocket.accept()
    app = websocket.app
    send_lock = asyncio.Lock()
    calls: dict[str, _BridgeCall] = {}
    connection: Any | None = None
    tearing_down = False
    negotiated_chunks = False
    negotiated_program_rpc = False
    negotiated_request_chunks = False
    # Chunked transfers from the requester, from their start frame until their
    # bytes are handed over or dropped. This registry is the assembly budget.
    transfers: dict[str, _InboundTransfer] = {}
    program_rpc_waiters: dict[
        str, tuple[str, ProgramRuntimeBinding, int, asyncio.Future[dict[str, Any] | None]]
    ] = {}
    # Pre-bound so open-phase rejections can still be attributed in logs.
    executor_id = ""
    requester_owner_id = ""
    target_owner_id = ""
    target_epoch = 0
    main_task = asyncio.current_task()
    retired = False
    retire_cancelled_main = False
    # One chunked transfer to the requester at a time: the requester then never
    # holds more than one of this bridge's transfers, and small frames still
    # interleave between chunks.
    transfer_lock = asyncio.Lock()
    # Cancel frames for nested program calls, written by one connection-owned
    # worker so that a cancelled relay never owns a write.
    cleanup_frames: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=BRIDGE_MAX_PROGRAM_RPCS)
    cleanup_worker: asyncio.Task[None] | None = None
    negotiated_program_chunks = False
    negotiated_event_chunks = False

    def retire(reason: str) -> None:
        """Stop writing and end the bridge; teardown settles every call on it.

        A requester that stops reading would otherwise keep every writer, and
        the send lock, waiting for as long as the socket stays open.
        """

        nonlocal retired, retire_cancelled_main
        if retired:
            return
        retired = True
        logger.warning(
            "controller bridge: retiring the connection",
            extra={
                "extra_data": {
                    "executor_id": executor_id,
                    "requester_owner_id": requester_owner_id,
                    "reason": reason,
                    "deadline_seconds": BRIDGE_SEND_TIMEOUT_SECONDS,
                }
            },
        )
        if main_task is not None and main_task is not asyncio.current_task() and not tearing_down:
            retire_cancelled_main = True
            main_task.cancel()

    async def send(frame: dict[str, Any], *, transfer_deadline: float | None = None) -> None:
        _bounded_frame(frame)
        async with send_lock:
            if retired:
                raise _BridgeRetired("Controller bridge was retired")
            if (
                transfer_deadline is not None
                and asyncio.get_running_loop().time() >= transfer_deadline
            ):
                # A late event loop can resume this transfer before its timer
                # fires; the deadline itself decides what is written.
                retire("transfer_deadline")
                raise _BridgeRetired("Controller bridge transfer missed its deadline")
            write_deadline = asyncio.timeout(BRIDGE_SEND_TIMEOUT_SECONDS)
            try:
                async with write_deadline:
                    await websocket.send_json(frame)
            except TimeoutError as exc:
                if not write_deadline.expired():
                    raise
                retire("write_deadline")
                raise _BridgeRetired("Controller bridge write missed its deadline") from exc

    async def send_chunked(
        prefix: str,
        call_id: str,
        value: dict[str, Any],
        *,
        label: str,
        start_fields: dict[str, Any] | None = None,
        frame_fields: dict[str, Any] | None = None,
    ) -> None:
        """Send one object as a chunked transfer within one transfer deadline.

        The value is encoded only once the transfer lock is held, so queued
        transfers do not each hold an encoded copy. A transfer that cannot finish
        in time means the requester is not reading; the bridge is retired.
        """

        async with transfer_lock:
            deadline = asyncio.timeout(BRIDGE_ASSEMBLY_TIMEOUT_SECONDS)
            try:
                async with deadline:
                    expires_at = deadline.when()
                    data = canonical_json_bytes(value)
                    if len(data) > BRIDGE_CHUNKED_MAX_BYTES:
                        del data
                        raise _BridgeProtocolError(
                            f"{capitalized_label(label)} exceeds maximum size"
                        )
                    frames = chunk_frames(
                        prefix,
                        call_id,
                        data,
                        label=label,
                        chunk_bytes=BRIDGE_CHUNK_BYTES,
                        max_chunks=BRIDGE_MAX_CHUNKS,
                        frame_ceiling=BRIDGE_CHUNK_FRAME_BYTES,
                        start_fields=start_fields,
                        frame_fields=frame_fields,
                    )
                    # The frame generator is the only owner of the encoded bytes.
                    del data
                    try:
                        for frame in frames:
                            await send(frame, transfer_deadline=expires_at)
                    except BridgeChunkError as exc:
                        raise _BridgeProtocolError(str(exc)) from exc
                    finally:
                        frames.close()
            except TimeoutError as exc:
                if not deadline.expired():
                    raise
                retire("transfer_deadline")
                raise _BridgeRetired("Controller bridge transfer missed its deadline") from exc

    def queue_cleanup(frame: dict[str, Any]) -> None:
        """Have the connection's cleanup worker write a cancel frame."""

        nonlocal cleanup_worker
        if tearing_down or retired:
            # The requester settles everything on this bridge when it ends.
            return
        try:
            cleanup_frames.put_nowait(frame)
        except asyncio.QueueFull:
            retire("cleanup_backlog")
            return
        if cleanup_worker is None or cleanup_worker.done():
            cleanup_worker = asyncio.create_task(
                run_cleanup(), name=f"bridge-cleanup-{executor_id}-{requester_owner_id}"
            )

    async def run_cleanup() -> None:
        while not cleanup_frames.empty() and not retired and not tearing_down:
            frame = cleanup_frames.get_nowait()
            with contextlib.suppress(Exception):
                await send(frame)

    def fail_transfer(key: str, message: str) -> None:
        """End a transfer so its waiter fails at once and its budget returns.

        A transfer a verification worker still decodes keeps its budget until
        the worker ends; the waiter then finds no transfer.
        """

        transfer = transfers.get(key)
        if transfer is None:
            return
        if not transfer.arrived.is_set():
            transfer.error = message
            transfer.arrived.set()
        if transfer.verifying:
            return
        transfer.discard()
        del transfers[key]

    try:
        open_frame = _bounded_frame(
            await asyncio.wait_for(
                websocket.receive_json(), timeout=BRIDGE_FIRST_FRAME_TIMEOUT_SECONDS
            )
        )
        if open_frame.get("type") != "open":
            raise ValueError("First bridge frame must be open")
        token = str(open_frame.get("token") or "")
        claims = app.state.providers.auth.verify_controller_jwt(token)
        requester_owner_id = str(open_frame.get("requester_owner_id") or "")
        if claims.get("sub") != requester_owner_id:
            raise PermissionError("Controller token subject mismatch")
        requester = await app.state.controller_directory.get_reachable(requester_owner_id)
        if requester is None:
            raise PermissionError("Requester controller is not live")

        executor_id = str(open_frame.get("executor_id") or "")
        target_owner_id = str(open_frame.get("target_owner_id") or "")
        target_epoch = int(open_frame.get("target_epoch") or 0)
        if target_owner_id != app.state.controller_runtime.owner_id:
            raise PermissionError("Bridge target owner mismatch")
        connection = app.state.providers.executor.websocket.get_local_connection(executor_id)
        owner: ExecutorConnectionOwner | None = (
            getattr(connection, "connection_owner", None) if connection is not None else None
        )
        if (
            connection is None
            or owner is None
            or owner.owner_id != target_owner_id
            or owner.epoch != target_epoch
            or not await app.state.executor_connection_ownership.is_current(owner)
        ):
            raise PermissionError("Bridge target owner epoch is stale")
        peer_version = open_frame.get("protocol_version")
        peer_capabilities = open_frame.get("capabilities")
        if not isinstance(peer_version, int) or isinstance(peer_version, bool):
            peer_version = 0
        if not isinstance(peer_capabilities, list):
            peer_capabilities = []
        negotiated_capabilities = {
            capability
            for capability, minimum_version in (
                ("result_chunks_v1", 1),
                ("program_rpc_v1", 2),
                ("request_chunks_v1", 2),
                ("program_rpc_chunks_v1", 2),
                ("event_chunks_v1", 2),
            )
            # Only what both ends offer: this end sends program calls and
            # events chunked on its own.
            if peer_version >= minimum_version
            and capability in peer_capabilities
            and capability in BRIDGE_CAPABILITIES
        }
        negotiated_chunks = "result_chunks_v1" in negotiated_capabilities
        negotiated_program_rpc = "program_rpc_v1" in negotiated_capabilities
        negotiated_request_chunks = "request_chunks_v1" in negotiated_capabilities
        negotiated_program_chunks = "program_rpc_chunks_v1" in negotiated_capabilities
        negotiated_event_chunks = "event_chunks_v1" in negotiated_capabilities
        await send(
            {
                "type": "opened",
                "executor_id": executor_id,
                "owner_id": owner.owner_id,
                "epoch": owner.epoch,
                "server_version": __version__,
                "protocol_version": BRIDGE_PROTOCOL_VERSION,
                "capabilities": list(BRIDGE_CAPABILITIES),
                "negotiated_capabilities": sorted(negotiated_capabilities),
                "executor_instance_id": getattr(connection, "executor_instance_id", None),
            }
        )
        logger.info(
            "controller bridge: opened",
            extra={
                "extra_data": {
                    "executor_id": executor_id,
                    "requester_owner_id": requester_owner_id,
                    "owner_id": owner.owner_id,
                    "epoch": owner.epoch,
                    "executor_instance_id": getattr(connection, "executor_instance_id", None),
                    "result_chunks": negotiated_chunks,
                    "program_rpc": negotiated_program_rpc,
                    "request_chunks": negotiated_request_chunks,
                    "program_rpc_chunks": negotiated_program_chunks,
                    "event_chunks": negotiated_event_chunks,
                }
            },
        )

        async def send_result(call_id: str, result: Any) -> None:
            if not isinstance(result, dict):
                raise _BridgeProtocolError("Bridge success result must be an object")
            try:
                await send({"type": "result", "call_id": call_id, "result": result})
                return
            except _FrameTooLarge:
                if not negotiated_chunks:
                    raise _BridgeProtocolError(
                        "Bridge result exceeds maximum frame size without negotiated chunking"
                    ) from None
            await send_chunked("result", call_id, result, label=_RESULT_LABEL)

        async def send_event(call_id: str, event: str, payload: Any) -> None:
            """Send one event; each call's events come from one sender, in order."""

            # Tool output and model stream items can be larger than one frame.
            try:
                await send(
                    {"type": "event", "call_id": call_id, "event": event, "payload": payload}
                )
                return
            except _FrameTooLarge:
                if not negotiated_event_chunks or not isinstance(payload, dict):
                    raise
            await send_chunked(
                "event", call_id, payload, label=_EVENT_LABEL, start_fields={"event": event}
            )

        def retrieve_call_failure(task: asyncio.Task[None]) -> None:
            """Collect a call task that could not write its error frame.

            ``run_call`` answers every failure itself; only the write of that
            answer can escape, when the bridge closed or was retired. The
            requester settles the call through its own disconnect path.
            """

            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.info(
                    "controller bridge: call ended after the bridge closed",
                    extra={
                        "extra_data": {
                            "executor_id": executor_id,
                            "requester_owner_id": requester_owner_id,
                            "error_type": type(exc).__name__,
                        }
                    },
                )

        def release_call(bridge_call_id: str, task: asyncio.Task[None] | None) -> None:
            call = calls.get(bridge_call_id)
            if call is not None and call.task is task:
                calls.pop(bridge_call_id)
                release_transfer(bridge_call_id)

        def release_transfer(key: str) -> None:
            """Drop a transfer and return its budget, unless its worker still holds the bytes."""

            transfer = transfers.get(key)
            if transfer is None or transfer.verifying:
                return
            transfer.discard()
            del transfers[key]

        def finish_verification(key: str, worker: asyncio.Future[Any]) -> None:
            # The worker has dropped the bytes. Its result goes to the waiting
            # task, or nowhere once that task was cancelled.
            transfer = transfers.get(key)
            if transfer is not None:
                transfer.verifying = False
            if not worker.cancelled():
                worker.exception()
            release_transfer(key)

        async def receive_payload(key: str, *, label: str) -> dict[str, Any]:
            """Wait for a chunked transfer to arrive, then verify it off the event loop."""

            found = transfers.get(key)
            if found is None:
                # Already failed and released, for example by a cancel.
                raise _TransferError(f"{capitalized_label(label)} was discarded")
            transfer = found
            del found
            try:
                try:
                    async with asyncio.timeout(BRIDGE_ASSEMBLY_TIMEOUT_SECONDS):
                        await transfer.arrived.wait()
                except TimeoutError as exc:
                    raise _TransferError(
                        f"{capitalized_label(label)} chunk assembly timed out"
                    ) from exc
                data, transfer.data = transfer.data, None
                if data is None:
                    raise _TransferError(
                        transfer.error or f"{capitalized_label(label)} was discarded"
                    )
                # Hand-over: the worker owns the bytes until it returns, and its
                # completion, not this task, returns the budget. Locals that
                # could reach the bytes or the result are deleted before an
                # exception leaves this frame, since a cancelled task keeps it.
                worker = asyncio.get_running_loop().run_in_executor(
                    None, _verify_payload, data, transfer.assembly.sha256, label
                )
                del data
                transfer.verifying = True
                worker.add_done_callback(partial(finish_verification, key))
                try:
                    outcome = await asyncio.shield(worker)
                finally:
                    del worker
            finally:
                del transfer
                release_transfer(key)
            if isinstance(outcome, str):
                raise _TransferError(outcome)
            return outcome

        async def run_call(frame: dict[str, Any], *, chunked: bool = False) -> None:
            bridge_call_id = str(frame["call_id"])
            accepted = False
            registered_program_binding: ProgramRuntimeBinding | None = None
            # Tasks this call owns; they end with it, and none start after that.
            progress_sender: asyncio.Task[None] | None = None
            progress_cancel: asyncio.Task[None] | None = None
            call_ended = False
            raw_operation = str(frame.get("operation") or "")
            operation = (
                raw_operation if raw_operation in {"rpc", "tool", "inference"} else "unknown"
            )

            def record_failure(
                *,
                delivery_state: str,
                reason: str,
                code: str | None = None,
                executor_instance_id: str | None = None,
            ) -> None:
                """Log and count one bridged operation failure.

                Every error frame the bridge emits passes through here so an
                operator can always attribute a forwarded tool failure to a
                concrete cause instead of the generic delivery message the
                requesting controller surfaces to the agent loop. ``reason`` is
                a bounded category safe for metric labels and logs.
                """

                EXECUTOR_BRIDGE_FAILURES.labels(
                    operation=operation or "unknown",
                    delivery_state=delivery_state,
                    reason=reason,
                ).inc()
                logger.warning(
                    "controller bridge: forwarded operation failed",
                    extra={
                        "extra_data": _bridge_failure_log_data(
                            executor_id=executor_id,
                            bridge_call_id=bridge_call_id,
                            requester_owner_id=requester_owner_id,
                            operation=operation,
                            delivery_state=delivery_state,
                            reason=reason,
                            code=code,
                            executor_instance_id=executor_instance_id,
                        )
                    },
                )

            async def on_sent(*accepting_identity: Any) -> None:
                nonlocal accepted
                accepted = True
                call = calls[bridge_call_id]
                call.accepted = True
                if (
                    len(accepting_identity) >= 2
                    and isinstance(accepting_identity[1], str)
                    and accepting_identity[1]
                ):
                    call.executor_instance_id = accepting_identity[1]
                else:
                    call.executor_instance_id = getattr(connection, "executor_instance_id", None)
                try:
                    await send({"type": "accepted", "call_id": bridge_call_id})
                except Exception:
                    # Acceptance is a physical-dispatch fact. A failed bridge
                    # notification must detach delivery, not cancel execution.
                    logger.debug(
                        "controller bridge: acceptance notification detached",
                        extra={
                            "extra_data": {
                                "executor_id": executor_id,
                                "bridge_call_id": bridge_call_id,
                                "executor_instance_id": call.executor_instance_id,
                            }
                        },
                    )

            async def relay_program_tool_call(params: dict[str, Any]) -> dict[str, Any]:
                bridge_call = calls.get(bridge_call_id)
                binding = bridge_call.program_binding if bridge_call is not None else None
                if (
                    not negotiated_program_rpc
                    or binding is None
                    or bridge_call is None
                    or not bridge_call.accepted
                    or program_rpc_key_from_params(params) != program_rpc_key(binding)
                    or app.state.providers.executor.websocket.get_local_connection(executor_id)
                    is not connection
                    or not await app.state.executor_connection_ownership.is_current(owner)
                ):
                    return ProgramToolValue(
                        text="The live program bridge binding is no longer valid.",
                        is_error=True,
                        outcome_certainty="unknown",
                    ).model_dump(mode="json")
                sequence = params.get("sequence")
                generation = params.get("kernel_generation")
                if (
                    isinstance(sequence, bool)
                    or not isinstance(sequence, int)
                    or sequence < 1
                    or isinstance(generation, bool)
                    or not isinstance(generation, int)
                    or generation < 1
                    or (
                        binding.expected_generation is not None
                        and generation != binding.expected_generation
                    )
                ):
                    return ProgramToolValue(
                        text="Nested program call generation or sequence is stale.",
                        is_error=True,
                        outcome_certainty="unknown",
                    ).model_dump(mode="json")
                if binding.expected_generation is None:
                    binding.expected_generation = generation
                if len(program_rpc_waiters) >= BRIDGE_MAX_PROGRAM_RPCS:
                    return ProgramToolValue(
                        text="Nested program bridge capacity is exhausted.",
                        is_error=True,
                    ).model_dump(mode="json")
                request_id = uuid.uuid4().hex
                # None: the result arrives as a chunked transfer.
                future: asyncio.Future[dict[str, Any] | None] = (
                    asyncio.get_running_loop().create_future()
                )
                program_rpc_waiters[request_id] = (
                    bridge_call_id,
                    binding,
                    sequence,
                    future,
                )
                try:
                    try:
                        await send(
                            {
                                "type": "program_tool_call",
                                "call_id": bridge_call_id,
                                "request_id": request_id,
                                "sequence": sequence,
                                "params": params,
                            }
                        )
                    except _FrameTooLarge:
                        if not negotiated_program_chunks:
                            # Peers without chunks keep the single-frame error.
                            raise ValueError("Bridge frame exceeds maximum size") from None
                        await send_chunked(
                            "program_call",
                            bridge_call_id,
                            params,
                            label=_PROGRAM_CALL_LABEL,
                            # ``sequence`` is the chunk sequence in chunk frames.
                            start_fields={
                                "program_sequence": sequence,
                                "binding_key": list(program_rpc_key(binding)),
                            },
                            frame_fields={"request_id": request_id},
                        )
                    result = await asyncio.wait_for(future, timeout=BRIDGE_MAX_TOOL_TIMEOUT_SECONDS)
                    if result is None:
                        try:
                            result = await receive_payload(
                                _program_result_key(request_id), label=_PROGRAM_RESULT_LABEL
                            )
                        except _TransferError as exc:
                            return ProgramToolValue(
                                text=f"Nested program result was not received: {exc}",
                                is_error=True,
                                outcome_certainty="unknown",
                            ).model_dump(mode="json")
                    try:
                        value = ProgramToolValue.model_validate(result)
                    except ValueError:
                        value = ProgramToolValue(
                            text="Forwarded nested response failed validation.",
                            is_error=True,
                            outcome_certainty="unknown",
                        )
                    del result
                    if binding.expected_generation is None:
                        binding.expected_generation = generation
                    return value.model_dump(mode="json")
                except asyncio.CancelledError:
                    # A requester-side cancel already removed the waiter.
                    if program_rpc_waiters.get(request_id) is not None:
                        queue_cleanup(
                            {
                                "type": "program_tool_call_cancel",
                                "call_id": bridge_call_id,
                                "request_id": request_id,
                            }
                        )
                    raise
                finally:
                    program_rpc_waiters.pop(request_id, None)
                    if not future.done():
                        future.cancel()
                    # A partial result transfer has no reader any more.
                    release_transfer(_program_result_key(request_id))

            try:
                payload = (
                    await receive_payload(bridge_call_id, label=_REQUEST_LABEL)
                    if chunked
                    else frame.get("payload")
                )
                current = app.state.providers.executor.websocket.get_local_connection(executor_id)
                if (
                    current is not connection
                    or not await app.state.executor_connection_ownership.is_current(owner)
                ):
                    raise PermissionError("Bridge owner changed before physical send")
                if not isinstance(payload, dict):
                    raise ValueError("Bridge call payload must be an object")
                requested_timeout = max(float(frame.get("timeout_seconds") or 300.0), 0.1)
                timeout = min(
                    requested_timeout,
                    (
                        BRIDGE_MAX_TOOL_TIMEOUT_SECONDS
                        if operation == "tool"
                        else BRIDGE_MAX_TIMEOUT_SECONDS
                    ),
                )
                if operation == "rpc":
                    method = str(payload.get("method") or "")
                    params = payload.get("params")
                    if not method or not isinstance(params, dict):
                        raise ValueError("Invalid rpc bridge payload")
                    stable_call_id = payload.get("stable_call_id")
                    replay_safe = payload.get("replay_safe") is True
                    if method == "executor.reconcile":
                        requested_executor_id = str(params.get("executor_id") or "")
                        if requested_executor_id != executor_id:
                            raise PermissionError("Bridge reconcile executor mismatch")
                        from cognis.api.executor_runtime import reconcile_executor

                        reconciled = await reconcile_executor(
                            app, executor_id, connection=connection
                        )
                        await send_result(bridge_call_id, {"reconciled": reconciled})
                        return
                    if method == "tool.list" and not params:
                        # Cache only at the physical owner, behind the same
                        # admission/ownership checks as an actual RPC send.
                        tools = await connection.list_tools(
                            timeout=timeout,
                            on_sent=on_sent,
                            stable_call_id=stable_call_id,
                        )
                        await send_result(
                            bridge_call_id,
                            {
                                "tools": tools,
                                # Requesters may cache only notification-backed catalogs.
                                "catalog_notifications": connection.tool_catalog_notified,
                            },
                        )
                        return
                    rpc_kwargs = {"timeout": timeout, "on_sent": on_sent}
                    if replay_safe:
                        rpc_kwargs.update(
                            stable_call_id=stable_call_id,
                            replay_safe=True,
                        )
                    result = await connection.rpc_call(method, params, **rpc_kwargs)
                    await send_result(bridge_call_id, result)
                elif operation == "tool":
                    tool_call = ToolCall.model_validate(payload.get("tool_call"))
                    calls[bridge_call_id].executor_call_id = tool_call.call_id
                    if tool_call.name == "python_execute":
                        if not negotiated_program_rpc:
                            raise PermissionError(
                                "Bridge peer does not support governed program RPC"
                            )
                        runtime_metadata = tool_call.runtime_metadata
                        binding_data = (
                            runtime_metadata.get("program_runtime")
                            if isinstance(runtime_metadata, dict)
                            else None
                        )
                        # The executor checks the caller's expected_generation and may
                        # start a fresh kernel at a new one, so child calls bind to
                        # the generation they first report.
                        registered_program_binding = ProgramRuntimeBinding.model_validate(
                            binding_data
                        ).model_copy(update={"expected_generation": None})
                        if (
                            registered_program_binding.executor_id != executor_id
                            or registered_program_binding.executor_instance_id
                            != getattr(connection, "executor_instance_id", None)
                            or registered_program_binding.program_id != tool_call.call_id
                        ):
                            raise PermissionError(
                                "Forwarded program call is not bound to this executor process"
                            )
                        calls[bridge_call_id].program_binding = registered_program_binding
                        connection.register_program_tool_call_handler(
                            registered_program_binding, relay_program_tool_call
                        )

                    # The executor connection runs the progress callback under its
                    # ownership fence, which allows five seconds; a chunked event can
                    # wait longer for the transfer lock and must not be cut off. The
                    # callback only queues the item, and one sender per call writes
                    # the call's progress in order.
                    progress_items: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
                        maxsize=BRIDGE_PROGRESS_MAX_PENDING
                    )
                    progress_overflowed = False

                    async def send_progress() -> None:
                        while True:
                            item = await progress_items.get()
                            try:
                                # Progress is advisory: an item the bridge cannot
                                # carry is dropped, as it was when the callback failed.
                                with contextlib.suppress(Exception):
                                    await send_event(bridge_call_id, "tool.progress", item)
                            finally:
                                del item
                                progress_items.task_done()

                    async def progress(chunk: str, stream: str | None) -> None:
                        nonlocal progress_overflowed, progress_sender, progress_cancel
                        if call_ended:
                            # A late item of a call that already ended has no sender.
                            return
                        try:
                            progress_items.put_nowait({"chunk": chunk, "stream": stream})
                        except asyncio.QueueFull:
                            if progress_cancel is None:
                                # The requester does not keep up: stop the tool, as
                                # the executor connection does for its own backlog.
                                progress_overflowed = True
                                progress_cancel = asyncio.create_task(
                                    connection.cancel_call(tool_call.call_id),
                                    name=f"bridge-progress-cancel-{bridge_call_id}",
                                )
                            return
                        if progress_sender is None:
                            progress_sender = asyncio.create_task(
                                send_progress(), name=f"bridge-progress-{bridge_call_id}"
                            )

                    result = await connection.tool_execute(
                        tool_call,
                        timeout_seconds=int(timeout),
                        output_chunk_callback=progress,
                        on_sent=on_sent,
                    )
                    if (
                        not await connection.wait_tool_progress(tool_call.call_id)
                        or progress_overflowed
                    ):
                        raise RuntimeError("Forwarded tool progress backpressure exceeded")
                    # Every progress item leaves before the result.
                    await progress_items.join()
                    await send_result(bridge_call_id, result.model_dump(mode="json"))
                elif operation == "inference":
                    request_id = str(payload.get("request_id") or "")
                    messages = payload.get("messages")
                    model = str(payload.get("model") or "")
                    kwargs = payload.get("kwargs") or {}
                    if (
                        not request_id
                        or not isinstance(messages, list)
                        or not model
                        or not isinstance(kwargs, dict)
                    ):
                        raise ValueError("Invalid inference bridge payload")
                    calls[bridge_call_id].inference_request_id = request_id
                    async for chunk in connection.llm_complete_stream(
                        request_id,
                        messages,
                        model,
                        on_sent=on_sent,
                        **kwargs,
                    ):
                        await send_event(bridge_call_id, "llm.chunk", chunk)
                    await send_result(bridge_call_id, {})
                else:
                    raise ValueError("Unsupported bridge operation")
            except asyncio.CancelledError:
                if accepted and not tearing_down:
                    record_failure(
                        delivery_state="accepted_unknown",
                        reason="cancelled_after_acceptance",
                        executor_instance_id=getattr(connection, "executor_instance_id", None),
                    )
                    await send(
                        {
                            "type": "error",
                            "call_id": bridge_call_id,
                            "delivery_state": "accepted_unknown",
                            "message": "Forwarded call cancelled after acceptance",
                            # Carry the accepting process identity so the
                            # requesting controller can reconcile instead of
                            # declaring the outcome unknowable.
                            "executor_instance_id": getattr(
                                connection, "executor_instance_id", None
                            ),
                        }
                    )
                raise
            except ExecutorRPCError as exc:
                record_failure(
                    delivery_state="terminal",
                    reason="executor_rpc_error",
                    code=str(exc.code),
                )
                await send(
                    {
                        "type": "error",
                        "call_id": bridge_call_id,
                        "delivery_state": "terminal",
                        "message": str(exc),
                        "code": exc.code,
                    }
                )
            except ExecutorDeliveryError as exc:
                connection_owner = getattr(connection, "connection_owner", None)
                record_failure(
                    delivery_state=exc.delivery_state.value,
                    reason="executor_delivery_error",
                    code=exc.code,
                    executor_instance_id=getattr(connection, "executor_instance_id", None),
                )
                await send(
                    {
                        "type": "error",
                        "call_id": bridge_call_id,
                        "delivery_state": exc.delivery_state.value,
                        "message": str(exc)[:500],
                        "code": exc.code,
                        "executor_id": exc.executor_id,
                        "generation": exc.generation,
                        "owner_id": exc.owner_id or getattr(connection_owner, "owner_id", None),
                        "epoch": exc.epoch or getattr(connection_owner, "epoch", None),
                        "same_executor_only": exc.same_executor_only,
                        "retry_after": exc.retry_after,
                        # Let the requesting controller reconcile the outcome
                        # with the same executor process after a reconnect.
                        "executor_instance_id": getattr(connection, "executor_instance_id", None),
                    }
                )
            except _TransferError as exc:
                record_failure(
                    delivery_state="not_sent",
                    reason="request_transfer_failed",
                    code=exc.code,
                )
                await send(
                    {
                        "type": "error",
                        "call_id": bridge_call_id,
                        "delivery_state": "not_sent",
                        "code": exc.code,
                        "message": str(exc)[:500],
                    }
                )
            except _BridgeProtocolError as exc:
                record_failure(
                    delivery_state="terminal",
                    reason="protocol_error",
                    code="protocol_error",
                )
                await send(
                    {
                        "type": "error",
                        "call_id": bridge_call_id,
                        "delivery_state": "terminal",
                        "code": "protocol_error",
                        "message": str(exc)[:500],
                    }
                )
            except Exception as exc:
                record_failure(
                    delivery_state="accepted_unknown" if accepted else "not_sent",
                    reason="bridge_local_error",
                    executor_instance_id=(
                        getattr(connection, "executor_instance_id", None) if accepted else None
                    ),
                )
                await send(
                    {
                        "type": "error",
                        "call_id": bridge_call_id,
                        "delivery_state": "accepted_unknown" if accepted else "not_sent",
                        "message": str(exc)[:500],
                        # Only an accepted call reached the executor, so only
                        # then is the accepting process identity meaningful for
                        # outcome reconciliation.
                        "executor_instance_id": (
                            getattr(connection, "executor_instance_id", None) if accepted else None
                        ),
                    }
                )
            finally:
                call_ended = True
                owned = [task for task in (progress_sender, progress_cancel) if task is not None]
                for task in owned:
                    task.cancel()
                if owned:
                    await asyncio.gather(*owned, return_exceptions=True)
                if registered_program_binding is not None:
                    with contextlib.suppress(Exception):
                        connection.unregister_program_tool_call_handler(registered_program_binding)
                    for request_id, (call_id, _binding, _sequence, future) in tuple(
                        program_rpc_waiters.items()
                    ):
                        if call_id != bridge_call_id:
                            continue
                        if not future.done():
                            future.set_exception(
                                ConnectionError("Forwarded program invocation ended.")
                            )
                        fail_transfer(
                            _program_result_key(request_id), "Forwarded program invocation ended"
                        )
                release_call(bridge_call_id, asyncio.current_task())

        def open_transfer(key: str, frame: dict[str, Any], *, label: str) -> _InboundTransfer:
            """Admit a chunked transfer start; reject it before reserving memory."""

            try:
                assembly = ChunkAssembly.start(
                    frame,
                    label=label,
                    chunk_bytes=BRIDGE_CHUNK_BYTES,
                    max_bytes=BRIDGE_CHUNKED_MAX_BYTES,
                    max_chunks=BRIDGE_MAX_CHUNKS,
                )
            except BridgeChunkError as exc:
                raise _TransferError(str(exc)) from exc
            if (
                len(transfers) >= BRIDGE_MAX_ACTIVE_ASSEMBLIES
                or sum(transfer.assembly.byte_length for transfer in transfers.values())
                + assembly.byte_length
                > BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES
            ):
                raise _TransferError(
                    f"{capitalized_label(label)} assembly limit exceeded",
                    code="executor_bridge_capacity",
                )
            transfer = transfers[key] = _InboundTransfer(assembly)
            return transfer

        def add_transfer_frame(key: str, frame: dict[str, Any], *, end: bool) -> None:
            """Add a chunk or the end frame; a broken transfer fails and returns its budget."""

            transfer = transfers.get(key)
            if transfer is None or transfer.arrived.is_set():
                return
            try:
                if end:
                    # Hand-over: the joined bytes move from the chunks to data.
                    transfer.data = transfer.assembly.finish(frame)
                    transfer.arrived.set()
                else:
                    transfer.assembly.add(frame)
            except BridgeChunkError as exc:
                fail_transfer(key, str(exc))

        async def handle_frame(frame: dict[str, Any]) -> None:
            """Handle one requester frame.

            A separate function keeps no locals between frames, so the previous
            frame never keeps a finished call, its payload or a transfer alive.
            """

            frame_type = frame.get("type")
            if frame_type in {"call", "call_start"}:
                call_id = str(frame.get("call_id") or "")
                if not call_id or call_id in calls or call_id in transfers:
                    raise ValueError("Invalid or duplicate bridge call ID")
                if len(calls) >= BRIDGE_MAX_CALLS:
                    await send(
                        {
                            "type": "error",
                            "call_id": call_id,
                            "delivery_state": "not_sent",
                            "code": "executor_bridge_capacity",
                            "message": "Bridge call limit exceeded",
                        }
                    )
                    return
                if frame_type == "call_start":
                    try:
                        if not negotiated_request_chunks:
                            raise _TransferError("Unnegotiated forwarded request chunks")
                        open_transfer(call_id, frame, label=_REQUEST_LABEL)
                    except _TransferError as exc:
                        logger.warning(
                            "controller bridge: chunked request rejected at start",
                            extra={
                                "extra_data": {
                                    "executor_id": executor_id,
                                    "bridge_call_id": call_id,
                                    "requester_owner_id": requester_owner_id,
                                    "code": exc.code,
                                    "reason": str(exc),
                                }
                            },
                        )
                        await send(
                            {
                                "type": "error",
                                "call_id": call_id,
                                "delivery_state": "not_sent",
                                "code": exc.code,
                                "message": str(exc)[:500],
                            }
                        )
                        return
                task = asyncio.create_task(
                    run_call(frame, chunked=frame_type == "call_start"),
                    name=f"bridge-call-{call_id}",
                )
                calls[call_id] = _BridgeCall(task=task)
                # Cancellation before the coroutine starts never enters its
                # finally block. Task completion must also release that slot.
                task.add_done_callback(partial(release_call, call_id))
                task.add_done_callback(retrieve_call_failure)
            elif frame_type in {"call_chunk", "call_end"}:
                call_id = str(frame.get("call_id") or "")
                transfer = transfers.get(call_id)
                if transfer is None:
                    # Frames still in flight after a rejected or expired
                    # transfer land here; the requester ignores the repeat.
                    if call_id not in calls:
                        await send(
                            {
                                "type": "error",
                                "call_id": call_id,
                                "delivery_state": "not_sent",
                                "code": "protocol_error",
                                "message": "Unexpected forwarded request chunk",
                            }
                        )
                    return
                add_transfer_frame(call_id, frame, end=frame_type == "call_end")
            elif frame_type == "cancel":
                call_id = str(frame.get("call_id") or "")
                # Drop a partial request before the next frame is read; one
                # that a worker is verifying is released when the worker ends.
                release_transfer(call_id)
                call = calls.get(call_id)
                if call is not None:
                    if call.executor_call_id:
                        await connection.cancel_call(call.executor_call_id)
                    if call.inference_request_id:
                        await connection.cancel_inference(call.inference_request_id)
                    call.task.cancel()
            elif frame_type in {"program_tool_call_result", "program_result_start"}:
                request_id = str(frame.get("request_id") or "")
                waiter = program_rpc_waiters.get(request_id)
                if waiter is None or waiter[3].done():
                    # Frames of an abandoned answer are dropped.
                    return
                expected_call_id, binding, sequence, future = waiter
                call_id = str(frame.get("call_id") or "")
                chunked = frame_type == "program_result_start"
                result = None if chunked else frame.get("result")
                # The binding is checked before the result is used, for a chunked
                # result before any of its bytes are reserved.
                valid = (
                    negotiated_program_rpc
                    and call_id == expected_call_id
                    and frame.get("binding_key") == list(program_rpc_key(binding))
                    and frame.get("program_sequence" if chunked else "sequence") == sequence
                    and (chunked or isinstance(result, dict))
                    and calls.get(call_id) is not None
                    and calls[call_id].accepted
                    and calls[call_id].program_binding == binding
                    and app.state.providers.executor.websocket.get_local_connection(executor_id)
                    is connection
                    and await app.state.executor_connection_ownership.is_current(owner)
                )
                if program_rpc_waiters.get(request_id) is not waiter or future.done():
                    # Cancelled during the ownership check: nobody reads this
                    # answer, and the cancel already released its transfer.
                    return
                rejection: str | None = (
                    None if valid else "Forwarded nested response binding is stale or invalid."
                )
                if rejection is None and chunked:
                    try:
                        if not negotiated_program_chunks:
                            raise _TransferError("Unnegotiated nested program result chunks")
                        open_transfer(
                            _program_result_key(request_id), frame, label=_PROGRAM_RESULT_LABEL
                        )
                    except _TransferError as exc:
                        rejection = f"Nested program result was not received: {exc}"
                if rejection is not None:
                    future.set_result(
                        ProgramToolValue(
                            text=rejection, is_error=True, outcome_certainty="unknown"
                        ).model_dump(mode="json")
                    )
                    if chunked:
                        # Stop the requester from sending chunks nobody reads.
                        queue_cleanup(
                            {
                                "type": "program_tool_call_cancel",
                                "call_id": call_id,
                                "request_id": request_id,
                            }
                        )
                    return
                if chunked:
                    future.set_result(None)
                    return
                try:
                    value = ProgramToolValue.model_validate(result)
                except Exception:
                    value = ProgramToolValue(
                        text="Forwarded nested response failed validation.",
                        is_error=True,
                        outcome_certainty="unknown",
                    )
                future.set_result(value.model_dump(mode="json"))
            elif frame_type in {"program_result_chunk", "program_result_end"}:
                request_id = str(frame.get("request_id") or "")
                key = _program_result_key(request_id)
                transfer = transfers.get(key)
                waiter = program_rpc_waiters.get(request_id)
                if transfer is None:
                    return
                if waiter is None or waiter[0] != str(frame.get("call_id") or ""):
                    # A frame naming another parent call breaks this transfer.
                    fail_transfer(key, "Nested program result chunk names another call")
                    return
                add_transfer_frame(key, frame, end=frame_type == "program_result_end")
            elif frame_type == "program_tool_call_cancel":
                request_id = str(frame.get("request_id") or "")
                waiter = program_rpc_waiters.get(request_id)
                if waiter is not None and waiter[0] == str(frame.get("call_id") or ""):
                    # Removed first, so the relay does not echo the cancel.
                    del program_rpc_waiters[request_id]
                    fail_transfer(
                        _program_result_key(request_id), "Nested program result was cancelled"
                    )
                    future = waiter[3]
                    if not future.done():
                        future.cancel()
            elif frame_type == "program_status":
                bridge_call_id = str(frame.get("call_id") or "")
                call = calls.get(bridge_call_id)
                params = frame.get("params")
                status_binding = call.program_binding if call is not None else None
                if (
                    negotiated_program_rpc
                    and call is not None
                    and call.accepted
                    and status_binding is not None
                    and isinstance(params, dict)
                    and params.get("program_id") == status_binding.program_id
                    and params.get("execution_id") == status_binding.execution_id
                    and params.get("scope_id") == status_binding.scope_id
                    and (
                        status_binding.expected_generation is None
                        or params.get("kernel_generation") == status_binding.expected_generation
                    )
                    and app.state.providers.executor.websocket.get_local_connection(executor_id)
                    is connection
                    and await app.state.executor_connection_ownership.is_current(owner)
                ):
                    await connection.send_program_status(params)
            else:
                raise ValueError("Unsupported bridge frame")

        while True:
            await handle_frame(_bounded_frame(await websocket.receive_json()))
    except asyncio.CancelledError:
        if retire_cancelled_main and main_task is not None:
            # The cancellation came from retire(), not from the server.
            main_task.uncancel()
    except (WebSocketDisconnect, _BridgeRetired):
        pass
    except Exception as exc:
        logger.warning(
            "controller executor bridge rejected",
            extra={
                "extra_data": {
                    "executor_id": executor_id,
                    "requester_owner_id": requester_owner_id,
                    "target_owner_id": target_owner_id,
                    "target_epoch": target_epoch,
                    "reason": type(exc).__name__,
                }
            },
            exc_info=True,
        )
        with contextlib.suppress(Exception):
            await send({"type": "error", "delivery_state": "not_sent", "message": str(exc)[:500]})
    finally:
        tearing_down = True
        for _request_id, (_call_id, _binding, _sequence, future) in tuple(
            program_rpc_waiters.items()
        ):
            if not future.done():
                future.set_exception(ConnectionError("Forwarded controller bridge disconnected."))
        # Waiters on partial transfers fail now instead of at their timeout;
        # transfers a worker still decodes are released when it ends.
        for key in tuple(transfers):
            fail_transfer(key, "Controller bridge disconnected")
            release_transfer(key)
        if cleanup_worker is not None:
            cleanup_worker.cancel()
            await asyncio.gather(cleanup_worker, return_exceptions=True)
        active_calls = tuple(calls.values())
        if active_calls:
            logger.warning(
                "controller bridge: closing with in-flight forwarded calls",
                extra={
                    "extra_data": {
                        "executor_id": executor_id,
                        "requester_owner_id": requester_owner_id,
                        "in_flight_calls": len(active_calls),
                        "executor_instance_id": getattr(connection, "executor_instance_id", None),
                    }
                },
            )
        provider = app.state.providers.executor.websocket
        detached_tool_calls = tuple(
            call for call in active_calls if call.accepted and call.executor_call_id
        )
        for call in active_calls:
            if call in detached_tool_calls:
                provider.track_detached_tool_call(call.task)
            else:
                call.task.cancel()
        cancellation_tasks: list[asyncio.Task[Any]] = []
        if connection is not None:
            for call in active_calls:
                if call.inference_request_id:
                    cancellation_tasks.append(
                        asyncio.create_task(connection.cancel_inference(call.inference_request_id))
                    )
        if cancellation_tasks:
            try:
                async with asyncio.timeout(3.0):
                    await asyncio.gather(*cancellation_tasks, return_exceptions=True)
            except TimeoutError:
                for task in cancellation_tasks:
                    task.cancel()
                await asyncio.gather(*cancellation_tasks, return_exceptions=True)
        cancelled_calls = tuple(call for call in active_calls if call not in detached_tool_calls)
        if cancelled_calls:
            call_tasks = tuple(call.task for call in cancelled_calls)
            try:
                async with asyncio.timeout(1.0):
                    await asyncio.gather(*call_tasks, return_exceptions=True)
            except TimeoutError:
                for task in call_tasks:
                    task.cancel()
                await asyncio.gather(*call_tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await websocket.close()
