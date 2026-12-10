"""Controller-to-controller forwarded executor connection."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import ClientConnection, connect

from cognis import json_codec as json
from cognis.logging import get_logger
from cognis.models.local_models import (
    OllamaRuntimeOperationStatus,
    OllamaRuntimeStartRequest,
    OllamaRuntimeStatus,
)
from cognis.models.program import ProgramRuntimeBinding
from cognis.models.tool import ExecutorCapabilities, ToolCall, ToolResult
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
    BRIDGE_MAX_QUEUED_CALLS,
    BRIDGE_QUEUE_TIMEOUT_SECONDS,
    BRIDGE_SEND_TIMEOUT_SECONDS,
)
from cognis.providers.executor.delivery import (
    DeliveryState,
    ExecutorDeliveryError,
    preserve_task_execution_on_interrupt,
)
from cognis.providers.executor.program_rpc import program_rpc_key, program_rpc_key_from_params
from cognis.providers.executor.shell_status import ShellStatusReads
from cognis.tools.registry import (
    TOOL_BACKGROUND_RPC_TIMEOUT_SECONDS,
    ToolBackgroundRequestOutcome,
    parse_tool_background_rpc_result,
)

_logger = get_logger(__name__)

BRIDGE_EVENT_QUEUE_SIZE = 128
BRIDGE_PROTOCOL_VERSION = 2
BRIDGE_CAPABILITIES = (
    "result_chunks_v1",
    "program_rpc_v1",
    "request_chunks_v1",
    "program_rpc_chunks_v1",
    "event_chunks_v1",
)
BRIDGE_MAX_FRAME_BYTES = 1024 * 1024
_RESULT_LABEL = "forwarded result"
_EVENT_LABEL = "forwarded event"
_REQUEST_LABEL = "forwarded request"
_PROGRAM_CALL_LABEL = "nested program call"
_PROGRAM_RESULT_LABEL = "nested program result"
_MIB = 1024 * 1024
# A retired proxy keeps serving its in-flight calls for at most this long. One
# session's transport failure must not abort another session's running tool.
BRIDGE_RETIRE_DRAIN_TIMEOUT_SECONDS = 600.0
# Cancel frames for abandoned calls wait here for the connection's cleanup
# worker. A full queue retires the transport instead of growing.
BRIDGE_MAX_PENDING_CLEANUPS = BRIDGE_MAX_CALLS
# One deadline for opening a bridge, including the wait for another call that
# is opening one: the sum of the connect, open-write and reply phases.
BRIDGE_OPEN_TIMEOUT_SECONDS = 30.0
# A forwarded inference stream that reports nothing for this long ends.
BRIDGE_INFERENCE_EVENT_TIMEOUT_SECONDS = 301.0


def _bridge_write_was_rejected(exc: Exception) -> bool:
    """Return whether the local bridge client rejected a write before transport."""

    return isinstance(exc, RuntimeError) and 'Cannot call "send" once' in str(exc)


def _settled_successfully(pending: _PendingCall) -> bool:
    """Return whether the call already has its result."""

    future = pending.future
    return future.done() and not future.cancelled() and future.exception() is None


class ForwardedDeliveryError(ExecutorDeliveryError):
    """Forwarded operation failure with explicit delivery certainty."""

    def __init__(
        self,
        message: str,
        delivery_state: DeliveryState | str,
        *,
        executor_id: str | None = None,
        generation: int | None = None,
        owner_id: str | None = None,
        epoch: int | None = None,
        code: str = "executor_delivery_failure",
        retry_after: float | None = None,
        executor_instance_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            delivery_state,
            code=code,
            executor_id=executor_id,
            generation=generation,
            owner_id=owner_id,
            epoch=epoch,
            retry_after=retry_after,
            executor_instance_id=executor_instance_id,
        )


@dataclass(slots=True)
class _QueuedEvent:
    """An event frame waiting for its consumer.

    ``size`` is the decoded byte count the requester charged for a chunked
    event, zero for a single frame. Only the requester sets it; nothing in
    the frame affects the accounting.
    """

    frame: dict[str, Any]
    size: int = 0


@dataclass(slots=True)
class _PendingCall:
    future: asyncio.Future[dict[str, Any]]
    events: asyncio.Queue[_QueuedEvent] = field(
        default_factory=lambda: asyncio.Queue(maxsize=BRIDGE_EVENT_QUEUE_SIZE)
    )
    accepted: bool = False
    # The write of the frame that lets the owner dispatch the call started.
    submitted: bool = False
    accepted_event: asyncio.Event = field(default_factory=asyncio.Event)
    # The owner sends one chunked transfer at a time, so a call has at most one
    # inbound assembly: its result, or the event named in ``assembly_event``.
    assembly: ChunkAssembly | None = None
    assembly_event: str | None = None
    assembly_timeout: asyncio.TimerHandle | None = None
    # The socket the call was admitted on; its frames go nowhere else.
    ws: ClientConnection | None = None
    # A write of one of the call's frames started; only then can the owner
    # hold anything a cleanup cancel must release.
    written: bool = False
    # Decoded bytes of chunked events waiting in ``events`` for the consumer.
    # They left the assembly budget; the connection bounds their sum instead.
    queued_event_bytes: int = 0
    # The owner answered the call with a result or an error.
    remote_outcome: bool = False
    # A cancel frame for the call is queued or was sent; never more than one.
    cleanup_queued: bool = False
    # The admitting caller's context. Cleanup that the receive loop or the
    # caller's own unwinding starts runs in it, because it decides whether
    # accepted task work may be cancelled.
    context: contextvars.Context = field(default_factory=contextvars.copy_context)


@dataclass(slots=True)
class _Cleanup:
    call_id: str
    ws: ClientConnection
    dispatched: bool
    # The abandoning caller's context, which decides whether accepted task
    # work must survive the cancel.
    context: contextvars.Context
    # Set for a nested program call: the frame is a program_tool_call_cancel.
    request_id: str | None = None


@dataclass(slots=True)
class _ProgramCallTransfer:
    """A nested program call whose parameters arrive in chunks from the owner."""

    call_id: str
    ws: ClientConnection
    assembly: ChunkAssembly
    sequence: Any
    binding_key: Any
    timeout: asyncio.TimerHandle | None = None


class _ProgramTransferExpired(Exception):
    """A chunked nested program result did not finish within its transfer deadline."""


class _CallSettled(Exception):
    """The call settled while its submission was still waiting."""


class _SettlementScope:
    """Interrupt a submission's waits as soon as its call settles.

    The owner's reply, a disconnect or ``close()`` completes the call's future.
    A submission waiting for a lock, the dispatch fence or a write then stops at
    once, so the caller reads the settled outcome and releases the call's slot,
    locks and bytes instead of holding them until the wait ends by itself. The
    caller's own cancellation still propagates as ``CancelledError``.
    """

    def __init__(self, future: asyncio.Future[Any]) -> None:
        self._future = future
        self._task: asyncio.Task[Any] | None = None
        self._cancelling = 0
        self._inside = False
        self._interrupted = False

    async def __aenter__(self) -> None:
        if self._future.done():
            raise _CallSettled
        self._task = asyncio.current_task()
        assert self._task is not None
        self._cancelling = self._task.cancelling()
        self._inside = True
        self._future.add_done_callback(self._interrupt)

    def _interrupt(self, _future: asyncio.Future[Any]) -> None:
        # The callback can run after the scope ended; it must not cancel the
        # caller's later work.
        if self._inside and self._task is not None:
            self._interrupted = True
            self._task.cancel()

    async def __aexit__(self, exc_type: type[BaseException] | None, *_exc: object) -> None:
        self._inside = False
        self._future.remove_done_callback(self._interrupt)
        if not self._interrupted or self._task is None:
            return
        if self._task.uncancel() <= self._cancelling and exc_type is asyncio.CancelledError:
            raise _CallSettled


def _bridge_url(internal_url: str) -> str:
    parsed = urlsplit(internal_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunsplit((scheme, parsed.netloc, "/api/internal/executor-bridge", "", ""))


class ForwardedExecutorConnection:
    """High-level executor connection proxied through the physical owner controller."""

    # The owner dispatches only after the dispatching frame, which is written only
    # after before_send returned, so no call runs before its binding is committed.
    binds_dispatch_before_send = True

    def __init__(
        self,
        *,
        executor_id: str,
        capabilities: ExecutorCapabilities,
        owner_id: str,
        epoch: int,
        owner_internal_url: str,
        requester_owner_id: str,
        auth_provider: Any,
    ) -> None:
        self.executor_id = executor_id
        self.capabilities = capabilities
        self.owner_id = owner_id
        self.epoch = epoch
        # Set by each list_tools from the owner's answer; owners without the
        # field (rolling upgrades) never allow caching.
        self.tool_catalog_notified = False
        self.owner_internal_url = owner_internal_url
        self._requester_owner_id = requester_owner_id
        self._auth = auth_provider
        self._ws: ClientConnection | None = None
        self._opening_ws: ClientConnection | None = None
        self._receiver: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        # One chunked transfer to the owner at a time (requests and nested
        # program results) keeps the owner within its assembly limits; small
        # frames still interleave between chunks.
        self._request_transfer_lock = asyncio.Lock()
        self._pending: dict[str, _PendingCall] = {}
        # Nested program calls whose parameters are still arriving, by request ID.
        self._program_call_transfers: dict[str, _ProgramCallTransfer] = {}
        self._program_tool_call_handlers: dict[
            tuple[str, str, str, str, str],
            Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        ] = {}
        self._program_tool_call_bindings: dict[
            tuple[str, str, str, str, str], ProgramRuntimeBinding
        ] = {}
        self._program_tool_call_tasks: dict[str, asyncio.Task[None]] = {}
        self._shell_status_reads = ShellStatusReads(self._fetch_background_shell_status)
        self._admission_waiters: deque[object] = deque()
        self._admission_changed = asyncio.Event()
        self._tool_bridge_ids: dict[str, str] = {}
        self._connected = False
        self._negotiated_capabilities: set[str] = set()
        self._assembly_bytes = 0
        self._active_assemblies = 0
        # Decoded chunked events no consumer has read yet, on this connection or
        # owned by callers whose successful calls already left it.
        self._unread_event_bytes = 0
        self._cleanup_queue: asyncio.Queue[_Cleanup] = asyncio.Queue(
            maxsize=BRIDGE_MAX_PENDING_CLEANUPS
        )
        self._cleanup_worker: asyncio.Task[None] | None = None
        self._closing = False
        self._retiring = False
        self._drain_task: asyncio.Task[None] | None = None
        self._pending_changed = asyncio.Event()
        self.executor_instance_id: str | None = None
        self.retirement_started_at: float | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def program_full_results(self) -> bool:
        """Whether nested program results reach the owner's executor complete.

        The executor must advertise ``PROGRAM_FULL_RESULTS_PROTOCOL`` (its owner
        persists that capability for the directory), and this bridge must carry
        nested results larger than one frame. Otherwise programs keep receiving
        the model-facing previews.
        """
        return (
            "program_rpc_chunks_v1" in self._negotiated_capabilities
            and self.capabilities.program_full_results is True
        )

    @property
    def program_environments(self) -> bool:
        """Whether the owner's executor runs program tools with environments and secrets."""
        return self.capabilities.program_environments is True

    def register_program_tool_call_handler(
        self,
        binding: ProgramRuntimeBinding,
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        if binding.executor_id != self.executor_id:
            raise ValueError("Program callback executor identity does not match this proxy.")
        if (
            self.executor_instance_id is not None
            and binding.executor_instance_id != self.executor_instance_id
        ):
            raise ValueError("Program callback process identity does not match this proxy.")
        self._program_tool_call_handlers[program_rpc_key(binding)] = handler
        self._program_tool_call_bindings[program_rpc_key(binding)] = binding

    def unregister_program_tool_call_handler(self, binding: ProgramRuntimeBinding) -> None:
        key = program_rpc_key(binding)
        self._program_tool_call_handlers.pop(key, None)
        self._program_tool_call_bindings.pop(key, None)

    async def _answer_program_tool_call(
        self,
        ws: ClientConnection,
        call_id: str,
        request_id: str,
        params: dict[str, Any],
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._program_tool_call_tasks[request_id] = task
        key = program_rpc_key_from_params(params)
        sequence = params.get("sequence")
        handler = self._program_tool_call_handlers.get(key) if key is not None else None
        try:
            if "program_rpc_v1" not in self._negotiated_capabilities or handler is None:
                result = {
                    "text": "The live program invocation is unavailable on this bridge.",
                    "is_error": True,
                    "outcome_certainty": "unknown",
                }
            else:
                result = await handler(params)
            # The answer no longer needs the parameters, which may be large.
            del params
            frame = {
                "type": "program_tool_call_result",
                "call_id": call_id,
                "request_id": request_id,
                "binding_key": list(key) if key is not None else [],
                "sequence": sequence,
                "result": result,
            }
            try:
                encoded = self._encode_frame(frame)
            except ForwardedDeliveryError:
                # Owners without program chunks keep the single-frame error.
                if "program_rpc_chunks_v1" not in self._negotiated_capabilities:
                    raise
                encoded = None
            del frame
            if encoded is not None:
                await self._send_encoded_on_connection(ws, encoded)
            else:
                await self._send_program_result_chunks(
                    ws, call_id, request_id, list(key) if key is not None else [], sequence, result
                )
        except _ProgramTransferExpired:
            # The owner holds a partial result; the cancel releases it there.
            self._queue_program_cleanup(ws, call_id, request_id)
        except asyncio.CancelledError:
            # A cancel from the owner unregisters the task first; anything else
            # (teardown also unregisters) is reported so the owner stops waiting.
            if self._program_tool_call_tasks.get(request_id) is task:
                self._queue_program_cleanup(ws, call_id, request_id)
            raise
        except Exception as exc:
            _logger.warning(
                "bridge client: nested program callback failed",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        "error_type": type(exc).__name__,
                    }
                },
            )
            with contextlib.suppress(Exception):
                await self._send_on_connection(
                    ws,
                    {
                        "type": "program_tool_call_result",
                        "call_id": call_id,
                        "request_id": request_id,
                        "binding_key": list(key) if key is not None else [],
                        "sequence": sequence,
                        "result": {
                            "text": "Nested program callback failed; outcome is unresolved.",
                            "is_error": True,
                            "outcome_certainty": "unknown",
                        },
                    },
                )
        finally:
            if self._program_tool_call_tasks.get(request_id) is task:
                self._program_tool_call_tasks.pop(request_id, None)

    async def _send_program_result_chunks(
        self,
        ws: ClientConnection,
        call_id: str,
        request_id: str,
        binding_key: list[Any],
        sequence: Any,
        result: dict[str, Any],
    ) -> None:
        """Send a nested program result larger than one frame, within one transfer deadline.

        Shares the transfer lock with chunked requests, so the owner assembles
        at most one transfer from this connection at a time. A write cut off by
        the deadline retires the transport; otherwise the caller cancels the
        partial result on the owner.
        """

        async with self._request_transfer_lock:
            deadline = asyncio.timeout(BRIDGE_ASSEMBLY_TIMEOUT_SECONDS)
            try:
                async with deadline:
                    expires_at = deadline.when()
                    assert expires_at is not None
                    data = canonical_json_bytes(result)
                    del result
                    size = len(data)
                    if size > BRIDGE_CHUNKED_MAX_BYTES:
                        del data
                        raise ForwardedDeliveryError(
                            f"Nested program result is {size / _MIB:.1f} MiB; the bridge "
                            f"carries at most {BRIDGE_CHUNKED_MAX_BYTES // _MIB} MiB",
                            "accepted_unknown",
                        )
                    frames = chunk_frames(
                        "program_result",
                        call_id,
                        data,
                        label=_PROGRAM_RESULT_LABEL,
                        chunk_bytes=BRIDGE_CHUNK_BYTES,
                        max_chunks=BRIDGE_MAX_CHUNKS,
                        frame_ceiling=BRIDGE_CHUNK_FRAME_BYTES,
                        # ``sequence`` is the chunk sequence in chunk frames.
                        start_fields={"binding_key": binding_key, "program_sequence": sequence},
                        frame_fields={"request_id": request_id},
                    )
                    # The frame generator is the only owner of the encoded result.
                    del data
                    try:
                        for frame in frames:
                            encoded = self._encode_frame(frame)
                            del frame
                            async with self._send_lock:
                                self._check_program_socket(ws)
                                if asyncio.get_running_loop().time() >= expires_at:
                                    # The timer may not have fired yet when a late
                                    # event loop resumes this transfer first.
                                    raise _ProgramTransferExpired
                                try:
                                    await self._write(ws, encoded)
                                except asyncio.CancelledError:
                                    if deadline.expired():
                                        # Still writing at the deadline: the owner is
                                        # not reading, as for a missed write deadline.
                                        ws.transport.abort()
                                    raise
                            # A fast socket may not yield; let other bridge traffic run.
                            await asyncio.sleep(0)
                    finally:
                        frames.close()
            except TimeoutError as exc:
                if not deadline.expired():
                    raise
                raise _ProgramTransferExpired from exc

    def _check_program_socket(self, ws: ClientConnection) -> None:
        if not self._connected or self._ws is not ws or self._closing:
            raise ForwardedDeliveryError(
                "The bridge carrying this program call is no longer live.",
                "accepted_unknown",
                executor_id=self.executor_id,
                owner_id=self.owner_id,
                epoch=self.epoch,
                executor_instance_id=self.executor_instance_id,
            )

    def _queue_program_cleanup(self, ws: ClientConnection, call_id: str, request_id: str) -> None:
        """Have the cleanup worker tell the owner a nested call ends without a result.

        Runs in the nested call's context, like every cleanup of this connection.
        """

        if self._closing or ws is not self._ws or not self._connected:
            # A closed or replaced socket ended the nested call on the owner.
            return
        self._put_cleanup(
            _Cleanup(call_id, ws, False, contextvars.copy_context(), request_id=request_id)
        )

    @property
    def closing(self) -> bool:
        return self._closing

    @property
    def retiring(self) -> bool:
        """Whether this proxy still drains in-flight calls but takes no new ones."""

        return self._retiring

    @property
    def pending_call_count(self) -> int:
        """Number of forwarded calls still awaiting an outcome."""

        return len(self._pending)

    @property
    def drain_task(self) -> asyncio.Task[None] | None:
        """Task draining a retired proxy, when retirement is active."""

        return self._drain_task

    async def retire(
        self,
        *,
        drain_timeout: float = BRIDGE_RETIRE_DRAIN_TIMEOUT_SECONDS,
    ) -> None:
        """Stop routing new calls here and close once in-flight calls finish.

        One proxy is shared by every session that targets the same remote
        executor owner. Closing it on a single call's transport failure would
        fail every other session's in-flight tool call, so a failed call retires
        the proxy instead: new calls build a fresh transport while existing calls
        are allowed to complete.
        """

        if self._closing or self._retiring:
            return
        self._retiring = True
        self._admission_changed.set()
        self.retirement_started_at = asyncio.get_running_loop().time()
        if not self._pending:
            await self.close()
            return
        _logger.info(
            "bridge client: retiring proxy with in-flight calls",
            extra={
                "extra_data": {
                    "executor_id": self.executor_id,
                    "owner_id": self.owner_id,
                    "epoch": self.epoch,
                    "in_flight_calls": len(self._pending),
                    "drain_timeout_seconds": drain_timeout,
                }
            },
        )
        self._drain_task = asyncio.create_task(
            self._drain_then_close(drain_timeout),
            name=f"forwarded-executor-drain-{self.executor_id}-{self.epoch}",
        )

    async def _drain_then_close(self, drain_timeout: float) -> None:
        deadline = asyncio.get_running_loop().time() + max(drain_timeout, 0.0)
        try:
            while self._pending:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                self._pending_changed.clear()
                if not self._pending:
                    break
                try:
                    await asyncio.wait_for(self._pending_changed.wait(), timeout=remaining)
                except TimeoutError:
                    break
        except asyncio.CancelledError:
            raise
        finally:
            if self._pending:
                _logger.warning(
                    "bridge client: retired proxy drain timed out",
                    extra={
                        "extra_data": {
                            "executor_id": self.executor_id,
                            "owner_id": self.owner_id,
                            "epoch": self.epoch,
                            "in_flight_calls": len(self._pending),
                        }
                    },
                )
            await asyncio.shield(self.close())

    def _clear_assembly(self, pending: _PendingCall) -> None:
        assembly = pending.assembly
        if assembly is not None:
            if pending.assembly_timeout is not None:
                pending.assembly_timeout.cancel()
                pending.assembly_timeout = None
            self._release_assembly(assembly)
            pending.assembly = None
            pending.assembly_event = None

    def _reserve_assembly(self, assembly: ChunkAssembly, label: str) -> str | None:
        """Take budget for an inbound transfer; return why not when it does not fit."""

        if self._assembly_bytes + assembly.byte_length > BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES:
            return f"{capitalized_label(label)} assembly aggregate limit exceeded"
        if self._active_assemblies >= BRIDGE_MAX_ACTIVE_ASSEMBLIES:
            return f"{capitalized_label(label)} assembly count limit exceeded"
        self._assembly_bytes += assembly.byte_length
        self._active_assemblies += 1
        return None

    def _release_assembly(self, assembly: ChunkAssembly) -> None:
        assembly.chunks.clear()
        self._assembly_bytes -= assembly.byte_length
        self._active_assemblies -= 1

    def _pop_pending(self, call_id: str) -> _PendingCall | None:
        pending = self._pending.pop(call_id, None)
        if pending is not None:
            self._clear_assembly(pending)
            # Unread chunked events change hands here. A call that settled
            # successfully keeps them, still counted in _unread_event_bytes:
            # they are part of its answer, and its caller owns them until it
            # reads them (_take_event) or lets go of the call (_release_call),
            # so a disconnect after the result loses nothing. Any other call
            # leaving the connection drops them together with their charge.
            if not _settled_successfully(pending):
                self._drop_queued_large_events(pending)
            self._pending_changed.set()
            self._admission_changed.set()
        return pending

    def _drop_queued_large_events(self, pending: _PendingCall) -> None:
        """Drop a call's unread chunked events and return their charge.

        Small events stay, as before; they count against no budget.
        """

        if not pending.queued_event_bytes:
            return
        kept: list[_QueuedEvent] = []
        while not pending.events.empty():
            entry = pending.events.get_nowait()
            if entry.size:
                self._release_event_bytes(pending, entry.size)
            else:
                kept.append(entry)
        for entry in kept:
            pending.events.put_nowait(entry)

    def _release_event_bytes(self, pending: _PendingCall, size: int) -> None:
        pending.queued_event_bytes -= size
        self._unread_event_bytes -= size

    def _queue_cleanup(
        self,
        call_id: str,
        pending: _PendingCall,
        *,
        context: contextvars.Context | None = None,
    ) -> None:
        """Have the connection's cleanup worker send a cancel frame for a call.

        A call gets at most one cancel, and only when one of its frames was
        written and the owner has not answered it. One worker owns every
        cleanup write and its queue is bounded, so callers never wait for a
        cleanup write and abandoned calls cannot pile up tasks. A full queue
        means the owner is not reading; the transport is retired and the
        disconnect path settles every call on it. The cancel runs in the
        admitting caller's context unless an explicit canceller passes its own.
        A request the owner never dispatched is always cancelled, since no
        accepted work can be interrupted.
        """

        ws = pending.ws
        if pending.cleanup_queued or not pending.written or pending.remote_outcome:
            return
        if _settled_successfully(pending):
            # The call already has its result; the owner holds nothing for it.
            return
        if self._closing or ws is None or ws is not self._ws or not self._connected:
            # A closed or replaced socket ended its calls on the owner already.
            return
        pending.cleanup_queued = True
        self._put_cleanup(
            _Cleanup(
                call_id,
                ws,
                pending.submitted,
                context if context is not None else pending.context,
            )
        )

    def _put_cleanup(self, cleanup: _Cleanup) -> None:
        try:
            self._cleanup_queue.put_nowait(cleanup)
        except asyncio.QueueFull:
            _logger.warning(
                "bridge client: cleanup backlog is full; dropping the connection",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        "owner_id": self.owner_id,
                        "epoch": self.epoch,
                        "pending_cleanups": self._cleanup_queue.qsize(),
                    }
                },
            )
            cleanup.ws.transport.abort()
            return
        if self._cleanup_worker is None or self._cleanup_worker.done():
            self._cleanup_worker = asyncio.create_task(
                self._run_cleanup(), name=f"forwarded-cleanup-{self.executor_id}-{self.epoch}"
            )

    async def _run_cleanup(self) -> None:
        while not self._closing:
            try:
                cleanup = self._cleanup_queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            # One entry at a time, in the abandoning caller's context.
            task = asyncio.create_task(
                self._send_cleanup(
                    cleanup.call_id, cleanup.ws, cleanup.dispatched, cleanup.request_id
                ),
                context=cleanup.context,
            )
            del cleanup
            with contextlib.suppress(Exception):
                await task

    async def _send_cleanup(
        self,
        call_id: str,
        ws: ClientConnection,
        dispatched: bool,
        request_id: str | None = None,
    ) -> None:
        if request_id is not None:
            # A nested program call ends without a result; this releases the
            # owner's waiter and any partial result it assembles.
            frame = {
                "type": "program_tool_call_cancel",
                "call_id": call_id,
                "request_id": request_id,
            }
        else:
            frame = {"type": "cancel", "call_id": call_id}
        if dispatched:
            try:
                async with asyncio.timeout(BRIDGE_SEND_TIMEOUT_SECONDS):
                    if await preserve_task_execution_on_interrupt():
                        return
            except TimeoutError:
                # An unanswered task check cannot authorize cancelling accepted work.
                return
        encoded = self._encode_frame(frame)
        async with self._send_lock:
            if self._closing or ws is not self._ws or not self._connected:
                return
            await self._write(ws, encoded)

    def _abandon_call(
        self, call_id: str, pending: _PendingCall, *, cancel_dispatched: bool = True
    ) -> None:
        """Release a call its caller stops waiting for, cancelling what the owner holds.

        Safe to repeat. ``_queue_cleanup`` decides whether the owner still
        holds anything; a failed dispatching write (``cancel_dispatched=False``)
        stays to be reconciled instead.
        """

        self._release_call(call_id, pending)
        if pending.submitted and not cancel_dispatched:
            return
        self._queue_cleanup(call_id, pending)

    def _protocol_failure(self, call_id: str, message: str) -> None:
        pending = self._pop_pending(call_id)
        if pending is None:
            return
        if not pending.future.done():
            pending.future.set_exception(ForwardedDeliveryError(message, "terminal"))
        self._queue_cleanup(call_id, pending)

    def _assembly_timeout(self, call_id: str, label: str) -> None:
        self._protocol_failure(call_id, f"{capitalized_label(label)} chunk assembly timed out")

    def _accept_result_start(
        self, call_id: str, frame: dict[str, Any], *, event: str | None = None
    ) -> None:
        """Start assembling a call's chunked result, or the named event when ``event`` is set."""

        label = _RESULT_LABEL if event is None else _EVENT_LABEL
        pending = self._pending.get(call_id)
        if pending is None:
            return
        if pending.assembly is not None or pending.future.done():
            self._protocol_failure(call_id, f"Duplicate {label} start")
            return
        try:
            assembly = ChunkAssembly.start(
                frame,
                label=label,
                chunk_bytes=BRIDGE_CHUNK_BYTES,
                max_bytes=BRIDGE_CHUNKED_MAX_BYTES,
                max_chunks=BRIDGE_MAX_CHUNKS,
            )
        except BridgeChunkError as exc:
            self._protocol_failure(call_id, str(exc))
            return
        if event is not None and (
            self._unread_event_bytes + assembly.byte_length > BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES
        ):
            # Consumers are not keeping up with large events; waiting events
            # are bounded per connection like assemblies, with their own limit.
            self._event_overflow(call_id, pending)
            return
        refusal = self._reserve_assembly(assembly, label)
        if refusal is not None:
            self._protocol_failure(call_id, refusal)
            return
        pending.assembly = assembly
        pending.assembly_event = event
        pending.assembly_timeout = asyncio.get_running_loop().call_later(
            BRIDGE_ASSEMBLY_TIMEOUT_SECONDS, self._assembly_timeout, call_id, label
        )

    def _accept_result_chunk(
        self, call_id: str, frame: dict[str, Any], *, is_event: bool = False
    ) -> None:
        label = _EVENT_LABEL if is_event else _RESULT_LABEL
        pending = self._pending.get(call_id)
        assembly = pending.assembly if pending is not None else None
        if assembly is None or (
            pending is not None and (pending.assembly_event is not None) != is_event
        ):
            self._protocol_failure(call_id, f"Malformed or out-of-order {label} chunk")
            return
        try:
            assembly.add(frame)
        except BridgeChunkError as exc:
            self._protocol_failure(call_id, str(exc))

    def _accept_result_end(
        self, call_id: str, frame: dict[str, Any], *, is_event: bool = False
    ) -> None:
        label = _EVENT_LABEL if is_event else _RESULT_LABEL
        pending = self._pending.get(call_id)
        if pending is None:
            return
        assembly = pending.assembly
        event = pending.assembly_event
        if assembly is None or (event is not None) != is_event:
            self._protocol_failure(call_id, f"Unexpected {label} end")
            return
        try:
            value = decode_canonical_object(assembly.finish(frame), assembly.sha256, label=label)
        except BridgeChunkError as exc:
            self._protocol_failure(call_id, str(exc))
            return
        # Decoded: the budget returns before the value is handed on.
        self._clear_assembly(pending)
        if event is not None:
            self._deliver_event(
                call_id,
                pending,
                {"type": "event", "call_id": call_id, "event": event, "payload": value},
                queued_bytes=assembly.byte_length,
            )
            return
        pending.remote_outcome = True
        if not pending.future.done():
            pending.future.set_result(value)

    def _deliver_event(
        self,
        call_id: str,
        pending: _PendingCall,
        frame: dict[str, Any],
        *,
        queued_bytes: int = 0,
    ) -> None:
        try:
            pending.events.put_nowait(_QueuedEvent(frame, queued_bytes))
        except asyncio.QueueFull:
            self._event_overflow(call_id, pending)
            return
        # Taking the event from the queue returns them (_take_event).
        pending.queued_event_bytes += queued_bytes
        self._unread_event_bytes += queued_bytes

    def _take_event(self, pending: _PendingCall, entry: _QueuedEvent) -> dict[str, Any]:
        """Account for an event the consumer took; return its payload."""

        self._release_event_bytes(pending, entry.size)
        return dict(entry.frame.get("payload") or {})

    async def _next_event(self, pending: _PendingCall, timeout: float) -> _QueuedEvent | None:
        """Wait for the call's next event; ``None`` when the call settled first.

        Raises ``TimeoutError`` when neither happens within ``timeout``.
        Consumers wait for events only here, and the caller takes the returned
        event with ``_take_event`` before its next await. The getter task is
        owned here: when the consumer leaves while the getter already took an
        event, that event's bytes are returned before the exit goes on.
        """

        if not pending.events.empty():
            return pending.events.get_nowait()
        getter = asyncio.create_task(pending.events.get())
        try:
            done, _ = await asyncio.wait(
                cast(set[asyncio.Future[Any]], {pending.future, getter}),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except BaseException:
            if getter.done() and not getter.cancelled():
                # Only the charge is returned: the payload is never read here,
                # so a malformed one cannot replace the exit's own exception.
                self._release_event_bytes(pending, getter.result().size)
            raise
        finally:
            # A getter cancelled before it took an event leaves it queued.
            if not getter.done():
                getter.cancel()
        if getter in done:
            return getter.result()
        if not done:
            raise TimeoutError
        return None

    def _event_overflow(self, call_id: str, pending: _PendingCall) -> None:
        if not pending.future.done():
            pending.future.set_exception(
                ForwardedDeliveryError(
                    "Forwarded event queue overflow",
                    "accepted_unknown",
                    executor_id=self.executor_id,
                    owner_id=self.owner_id,
                    epoch=self.epoch,
                    executor_instance_id=self.executor_instance_id,
                )
            )
        self._pop_pending(call_id)
        self._queue_cleanup(call_id, pending)

    async def _ensure_open(self) -> None:
        if self._closing:
            raise ForwardedDeliveryError("Controller bridge is closing", "not_sent")
        if self._connected and self._ws is not None:
            return
        failed: ClientConnection | None = None
        open_deadline = asyncio.timeout(BRIDGE_OPEN_TIMEOUT_SECONDS)
        try:
            # One deadline covers waiting behind another opener and the handshake.
            async with open_deadline, self._connect_lock:
                if self._closing:
                    raise ForwardedDeliveryError("Controller bridge is closing", "not_sent")
                if self._connected and self._ws is not None:
                    return
                try:
                    await self._open_locked()
                except BaseException:
                    failed, self._opening_ws = self._opening_ws, None
                    raise
        except TimeoutError as exc:
            if not open_deadline.expired():
                raise
            raise ForwardedDeliveryError(
                f"Controller bridge did not open within {BRIDGE_OPEN_TIMEOUT_SECONDS:g} seconds",
                "not_sent",
            ) from exc
        finally:
            if failed is not None:
                # Closed after the connect lock is released, so the next opener
                # does not wait for a socket that never became the bridge.
                await self._close_unpublished(failed)

    async def _close_unpublished(self, ws: ClientConnection) -> None:
        """Close a socket that never became the bridge, within the write deadline."""

        try:
            async with asyncio.timeout(BRIDGE_SEND_TIMEOUT_SECONDS):
                await asyncio.shield(ws.close())
        except asyncio.CancelledError:
            ws.transport.abort()
            raise
        except Exception:
            # A close that fails or misses its deadline drops the transport instead.
            ws.transport.abort()

    async def _open_locked(self) -> None:
        """Open, verify and publish the bridge socket.

        Runs under ``_connect_lock``. On failure the socket stays in
        ``_opening_ws`` for the caller, which closes it after the lock.
        """

        token = self._auth.sign_controller_jwt(self._requester_owner_id, 30)
        ws = await connect(
            _bridge_url(self.owner_internal_url),
            max_size=BRIDGE_MAX_FRAME_BYTES,
            open_timeout=10,
            close_timeout=5,
        )
        self._opening_ws = ws
        if self._closing:
            raise ForwardedDeliveryError("Controller bridge is closing", "not_sent")
        await self._write(
            ws,
            json.dumps(
                {
                    "type": "open",
                    "token": token,
                    "requester_owner_id": self._requester_owner_id,
                    "executor_id": self.executor_id,
                    "target_owner_id": self.owner_id,
                    "target_epoch": self.epoch,
                    "protocol_version": BRIDGE_PROTOCOL_VERSION,
                    "capabilities": list(BRIDGE_CAPABILITIES),
                }
            ),
        )
        response = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if self._closing:
            raise ForwardedDeliveryError("Controller bridge is closing", "not_sent")
        if (
            response.get("type") != "opened"
            or response.get("owner_id") != self.owner_id
            or int(response.get("epoch") or 0) != self.epoch
        ):
            raise ForwardedDeliveryError(
                str(response.get("message") or "Bridge open rejected"),
                "not_sent",
            )
        server_version = response.get("protocol_version")
        server_capabilities = response.get("capabilities")
        negotiated = response.get("negotiated_capabilities")
        if not isinstance(server_version, int) or isinstance(server_version, bool):
            server_version = 0
        negotiated_capabilities = {
            capability
            for capability, minimum_version in (
                ("result_chunks_v1", 1),
                ("program_rpc_v1", 2),
                ("request_chunks_v1", 2),
                ("program_rpc_chunks_v1", 2),
                ("event_chunks_v1", 2),
            )
            if server_version >= minimum_version
            and isinstance(server_capabilities, list)
            and capability in server_capabilities
            and isinstance(negotiated, list)
            and capability in negotiated
        }
        if self._closing:
            raise ForwardedDeliveryError("Controller bridge is closing", "not_sent")
        self._negotiated_capabilities = negotiated_capabilities
        instance_id = response.get("executor_instance_id")
        self.executor_instance_id = instance_id if isinstance(instance_id, str) else None
        self._opening_ws = None
        self._ws = ws
        self._connected = True
        self._receiver = asyncio.create_task(
            self._receive_loop(),
            name=f"forwarded-executor-{self.executor_id}-{self.epoch}",
        )

    async def prepare_program_runtime(self) -> bool:
        """Open and verify the reverse-RPC bridge before a program is dispatched."""
        await self._ensure_open()
        return (
            "program_rpc_v1" in self._negotiated_capabilities
            and isinstance(self.executor_instance_id, str)
            and bool(self.executor_instance_id)
        )

    async def send_program_status(self, params: dict[str, Any]) -> bool:
        """Relay one live approval status update to the physical executor owner."""
        program_id = params.get("program_id")
        bridge_call_id = (
            self._tool_bridge_ids.get(program_id) if isinstance(program_id, str) else None
        )
        pending = self._pending.get(bridge_call_id) if bridge_call_id else None
        ws = self._ws
        binding_key = program_rpc_key_from_params(
            {
                **params,
                "executor_id": self.executor_id,
                "executor_instance_id": self.executor_instance_id,
            }
        )
        binding = self._program_tool_call_bindings.get(binding_key) if binding_key else None
        if (
            pending is None
            or not pending.submitted
            or "program_rpc_v1" not in self._negotiated_capabilities
            or not self._connected
            or ws is None
            or binding is None
            or (
                binding.expected_generation is not None
                and params.get("kernel_generation") != binding.expected_generation
            )
        ):
            return False
        await self._send_on_connection(
            ws, {"type": "program_status", "call_id": bridge_call_id, "params": params}
        )
        return True

    @staticmethod
    def _encode_frame(frame: dict[str, Any]) -> str:
        encoded = json.dumps(frame, separators=(",", ":")).encode("utf-8")
        if len(encoded) > BRIDGE_MAX_FRAME_BYTES:
            # The error's traceback keeps this frame alive; do not let it keep
            # an encoded copy of the request as well.
            del encoded
            raise ForwardedDeliveryError("Bridge frame exceeds maximum size", "not_sent")
        return encoded.decode("utf-8")

    async def _write_call_frame(
        self,
        call_id: str,
        pending: _PendingCall,
        encoded: str,
        *,
        dispatching: bool,
        before_send: Callable[[], Awaitable[None]] | None = None,
        transfer_deadline: asyncio.Timeout | None = None,
    ) -> None:
        """Write one frame of a call on the socket the call was admitted on.

        Runs inside the call's settlement scope. The dispatch fence runs under
        the send lock directly before the dispatching frame, so its ownership
        check stays authoritative for what is written; it holds the shared lock,
        so it has the write deadline too. Nothing is written for a call that is
        no longer pending or whose socket was replaced.
        """

        async with self._send_lock:
            if before_send is not None:
                fence_deadline = asyncio.timeout(BRIDGE_SEND_TIMEOUT_SECONDS)
                try:
                    async with fence_deadline:
                        await before_send()
                except TimeoutError as exc:
                    if not fence_deadline.expired():
                        # The check's own timeout is its answer, not the bridge's.
                        raise
                    raise self._not_sent(
                        "Executor dispatch check did not finish before the bridge write deadline"
                    ) from exc
            if pending.future.done():
                raise _CallSettled
            ws = pending.ws
            if (
                self._pending.get(call_id) is not pending
                or ws is None
                or ws is not self._ws
                or not self._connected
                or self._closing
            ):
                raise self._not_sent("Controller bridge changed before the call was written")
            if transfer_deadline is not None:
                deadline = transfer_deadline.when()
                # The timer may not have fired yet when a late event loop resumes
                # this call first; the deadline itself decides what is written.
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    raise self._transfer_expired()
            pending.written = True
            if dispatching:
                # The owner may dispatch as soon as this frame arrives, so any
                # failure from here on leaves the outcome unknown. That holds even
                # when an owner not_sent reply races a failing write: unknown
                # leads to reconciliation, never to a blind resend.
                pending.submitted = True
            try:
                await self._write(ws, encoded)
            except asyncio.CancelledError:
                if transfer_deadline is not None and transfer_deadline.expired():
                    # A transfer still writing at its deadline is backpressured,
                    # like a write that misses its own deadline.
                    ws.transport.abort()
                raise
            except Exception as exc:
                if dispatching:
                    raise
                # The owner dispatches only after call_end; a lost chunk was not delivered.
                raise self._not_sent("Bridge request transfer failed before dispatch") from exc

    async def _write(self, ws: ClientConnection, encoded: str) -> None:
        """Write one frame within the bridge write deadline.

        Every frame goes through here; writers on a published connection hold
        ``_send_lock``. A peer that stops reading would otherwise block the
        write, and the lock, for as long as the socket stays open. A write that
        misses the deadline retires the transport like a disconnect: the
        receive loop settles the pending calls and the next call reconnects.
        """

        try:
            async with asyncio.timeout(BRIDGE_SEND_TIMEOUT_SECONDS):
                await ws.send(encoded)
        except TimeoutError:
            _logger.warning(
                "bridge client: frame write missed its deadline; dropping the connection",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        "owner_id": self.owner_id,
                        "epoch": self.epoch,
                        "deadline_seconds": BRIDGE_SEND_TIMEOUT_SECONDS,
                    }
                },
            )
            ws.transport.abort()
            raise

    async def _submit_call(
        self,
        call_id: str,
        pending: _PendingCall,
        frame: dict[str, Any],
        *,
        before_send: Callable[[], Awaitable[None]] | None,
    ) -> None:
        encoded: str | None
        try:
            encoded = self._encode_frame(frame)
        except ForwardedDeliveryError:
            # Peers without request chunks keep the single-frame limit and error.
            if "request_chunks_v1" not in self._negotiated_capabilities:
                raise
            encoded = None
        if encoded is None:
            # Wait outside the handler: the pending exception's traceback would
            # keep the oversized probe alive while the call is queued.
            await self._send_chunked_call(call_id, pending, frame, before_send=before_send)
            return
        await self._write_call_frame(
            call_id, pending, encoded, dispatching=True, before_send=before_send
        )

    def _not_sent(
        self, message: str, *, code: str = "executor_delivery_failure"
    ) -> ForwardedDeliveryError:
        return ForwardedDeliveryError(
            message,
            "not_sent",
            code=code,
            executor_id=self.executor_id,
            owner_id=self.owner_id,
            epoch=self.epoch,
        )

    async def _send_chunked_call(
        self,
        call_id: str,
        pending: _PendingCall,
        frame: dict[str, Any],
        *,
        before_send: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Stream an oversized call payload to an owner that negotiated request chunks.

        The owner dispatches only after it verified ``call_end``. Until that frame
        is written, a failed or cancelled transfer was not delivered.
        """

        # Encode under the transfer lock so that queued calls do not each hold
        # an encoded copy of their payload. A waiter ends at once when its own
        # call settles or its caller cancels; otherwise it waits at most one
        # transfer deadline per transfer ahead of it, and the call limit caps
        # how many those can be.
        async with self._request_transfer_lock:
            transfer_deadline = asyncio.timeout(BRIDGE_ASSEMBLY_TIMEOUT_SECONDS)
            try:
                async with transfer_deadline:
                    await self._transfer_chunks(
                        call_id, pending, frame, before_send, transfer_deadline
                    )
            except TimeoutError as exc:
                if not transfer_deadline.expired() or pending.submitted:
                    # Expiry while call_end was written keeps its classification.
                    raise
                raise self._transfer_expired() from exc

    def _transfer_expired(self) -> ForwardedDeliveryError:
        return self._not_sent(
            "Forwarded request transfer did not finish within "
            f"{BRIDGE_ASSEMBLY_TIMEOUT_SECONDS:g} seconds"
        )

    async def _transfer_chunks(
        self,
        call_id: str,
        pending: _PendingCall,
        frame: dict[str, Any],
        before_send: Callable[[], Awaitable[None]] | None,
        transfer_deadline: asyncio.Timeout,
    ) -> None:
        """Encode a call and write its chunks; runs under the transfer lock and deadline."""

        if "request_chunks_v1" not in self._negotiated_capabilities:
            raise self._not_sent("Bridge frame exceeds maximum size")
        try:
            data = canonical_json_bytes(frame["payload"])
        except (TypeError, ValueError, UnicodeError) as exc:
            raise self._not_sent("Forwarded request cannot be encoded for chunking") from exc
        size = len(data)
        if size > BRIDGE_CHUNKED_MAX_BYTES:
            # The error's traceback keeps this frame; keep only the size.
            del data
            raise self._not_sent(
                f"Forwarded executor request is {size / _MIB:.1f} MiB; the bridge "
                "between controller replicas carries at most "
                f"{BRIDGE_CHUNKED_MAX_BYTES // _MIB} MiB per request",
                code="executor_request_too_large",
            )
        frames = chunk_frames(
            "call",
            call_id,
            data,
            label=_REQUEST_LABEL,
            chunk_bytes=BRIDGE_CHUNK_BYTES,
            max_chunks=BRIDGE_MAX_CHUNKS,
            frame_ceiling=BRIDGE_CHUNK_FRAME_BYTES,
            start_fields={
                "operation": frame["operation"],
                "timeout_seconds": frame["timeout_seconds"],
            },
        )
        # The frame generator is the only owner of the encoded request; closing
        # it frees the bytes even if an exception keeps this frame.
        del data
        try:
            while True:
                try:
                    chunk_frame = next(frames)
                except StopIteration:
                    return
                except BridgeChunkError as exc:
                    raise self._not_sent(str(exc)) from exc
                dispatching = chunk_frame["type"] == "call_end"
                await self._write_call_frame(
                    call_id,
                    pending,
                    self._encode_frame(chunk_frame),
                    dispatching=dispatching,
                    before_send=before_send if dispatching else None,
                    transfer_deadline=transfer_deadline,
                )
                # A fast socket may not yield; let other bridge traffic run.
                await asyncio.sleep(0)
        finally:
            frames.close()

    async def _send_on_connection(self, ws: ClientConnection, frame: dict[str, Any]) -> None:
        """Send a reverse-RPC reply only on the socket that delivered its request."""
        await self._send_encoded_on_connection(ws, self._encode_frame(frame))

    async def _send_encoded_on_connection(self, ws: ClientConnection, encoded: str) -> None:
        async with self._send_lock:
            self._check_program_socket(ws)
            await self._write(ws, encoded)

    async def _refuse_program_call(
        self,
        ws: ClientConnection,
        call_id: str,
        request_id: str,
        binding_key: Any,
        sequence: Any,
        text: str,
    ) -> None:
        """Answer a nested call that never reached its handler; the tool did not run."""

        with contextlib.suppress(Exception):
            await self._send_on_connection(
                ws,
                {
                    "type": "program_tool_call_result",
                    "call_id": call_id,
                    "request_id": request_id,
                    "binding_key": binding_key,
                    "sequence": sequence,
                    "result": {"text": text, "is_error": True, "outcome_certainty": "known"},
                },
            )

    async def _dispatch_program_call(
        self, ws: ClientConnection, call_id: str, request_id: str, params: dict[str, Any]
    ) -> None:
        if len(self._program_tool_call_tasks) >= BRIDGE_MAX_PROGRAM_RPCS:
            key = program_rpc_key_from_params(params)
            await self._refuse_program_call(
                ws,
                call_id,
                request_id,
                list(key) if key is not None else [],
                params.get("sequence"),
                "Nested program bridge capacity is exhausted.",
            )
            return
        task = asyncio.create_task(
            self._answer_program_tool_call(ws, call_id, request_id, params),
            name=f"forwarded-program-rpc-{request_id}",
        )
        self._program_tool_call_tasks[request_id] = task

    def _drop_program_call_transfer(self, request_id: str) -> _ProgramCallTransfer | None:
        transfer = self._program_call_transfers.pop(request_id, None)
        if transfer is not None:
            if transfer.timeout is not None:
                transfer.timeout.cancel()
                transfer.timeout = None
            self._release_assembly(transfer.assembly)
        return transfer

    def _program_call_transfer_timeout(self, request_id: str) -> None:
        transfer = self._drop_program_call_transfer(request_id)
        if transfer is None:
            return
        # Registered like an answer, so teardown also stops this write.
        task = asyncio.create_task(
            self._refuse_program_call(
                transfer.ws,
                transfer.call_id,
                request_id,
                transfer.binding_key,
                transfer.sequence,
                f"{capitalized_label(_PROGRAM_CALL_LABEL)} chunk assembly timed out",
            ),
            name=f"forwarded-program-refusal-{request_id}",
        )
        self._program_tool_call_tasks[request_id] = task

        def unregister(done: asyncio.Task[None]) -> None:
            if self._program_tool_call_tasks.get(request_id) is done:
                del self._program_tool_call_tasks[request_id]

        task.add_done_callback(unregister)

    async def _accept_program_call_frame(
        self, ws: ClientConnection, call_id: str, frame: dict[str, Any]
    ) -> None:
        """Assemble a nested call's parameters; dispatch them once decoded."""

        frame_type = frame.get("type")
        request_id = str(frame.get("request_id") or "")
        if frame_type == "program_call_start":
            if (
                "program_rpc_chunks_v1" not in self._negotiated_capabilities
                or not call_id
                or not request_id
                or request_id in self._program_call_transfers
                or request_id in self._program_tool_call_tasks
            ):
                return
            binding_key, sequence = frame.get("binding_key"), frame.get("program_sequence")
            refusal: str | None
            try:
                assembly = ChunkAssembly.start(
                    frame,
                    label=_PROGRAM_CALL_LABEL,
                    chunk_bytes=BRIDGE_CHUNK_BYTES,
                    max_bytes=BRIDGE_CHUNKED_MAX_BYTES,
                    max_chunks=BRIDGE_MAX_CHUNKS,
                )
            except BridgeChunkError as exc:
                refusal = str(exc)
            else:
                refusal = self._reserve_assembly(assembly, _PROGRAM_CALL_LABEL)
            if refusal is not None:
                await self._refuse_program_call(
                    ws, call_id, request_id, binding_key, sequence, refusal
                )
                return
            transfer = _ProgramCallTransfer(call_id, ws, assembly, sequence, binding_key)
            transfer.timeout = asyncio.get_running_loop().call_later(
                BRIDGE_ASSEMBLY_TIMEOUT_SECONDS, self._program_call_transfer_timeout, request_id
            )
            self._program_call_transfers[request_id] = transfer
            return
        found = self._program_call_transfers.get(request_id)
        if found is None:
            # Frames of a dropped or cancelled transfer.
            return
        binding_key, sequence = found.binding_key, found.sequence
        if found.call_id != call_id:
            # A frame naming another parent call breaks this transfer.
            self._drop_program_call_transfer(request_id)
            await self._refuse_program_call(
                ws,
                found.call_id,
                request_id,
                binding_key,
                sequence,
                "Nested program call chunk names another call",
            )
            return
        try:
            if frame_type == "program_call_chunk":
                found.assembly.add(frame)
                return
            params = decode_canonical_object(
                found.assembly.finish(frame), found.assembly.sha256, label=_PROGRAM_CALL_LABEL
            )
        except BridgeChunkError as exc:
            self._drop_program_call_transfer(request_id)
            await self._refuse_program_call(
                ws, call_id, request_id, binding_key, sequence, str(exc)
            )
            return
        finally:
            del found
        # Decoded: the budget returns before the parameters are handed on.
        self._drop_program_call_transfer(request_id)
        key = program_rpc_key_from_params(params)
        if key is None or binding_key != list(key) or sequence != params.get("sequence"):
            # The start frame routed this call; the parameters must agree.
            await self._refuse_program_call(
                ws,
                call_id,
                request_id,
                binding_key,
                sequence,
                "Nested program call does not match its transfer",
            )
            return
        await self._dispatch_program_call(ws, call_id, request_id, params)

    async def _handle_frame(self, receiver_ws: ClientConnection, raw: Any) -> None:
        """Handle one frame from the owner.

        A separate function keeps nothing between frames: a settled call's
        future, its result or its error traceback (which reaches the caller's
        request) must not stay alive while the bridge waits for the next frame.
        """

        frame = json.loads(raw)
        call_id = str(frame.get("call_id") or "")
        frame_type = frame.get("type")
        if frame_type == "program_tool_call":
            request_id = str(frame.get("request_id") or "")
            params = frame.get("params")
            if (
                "program_rpc_v1" not in self._negotiated_capabilities
                or not call_id
                or not request_id
                or not isinstance(params, dict)
            ):
                return
            await self._dispatch_program_call(receiver_ws, call_id, request_id, params)
            return
        if frame_type in {"program_call_start", "program_call_chunk", "program_call_end"}:
            await self._accept_program_call_frame(receiver_ws, call_id, frame)
            return
        if frame_type == "program_tool_call_cancel":
            request_id = str(frame.get("request_id") or "")
            # Unregistered first, so the answer does not echo the cancel.
            program_task = self._program_tool_call_tasks.pop(request_id, None)
            if program_task is not None and not program_task.done():
                program_task.cancel()
            self._drop_program_call_transfer(request_id)
            return
        pending = self._pending.get(call_id)
        if pending is None:
            return
        if frame_type == "accepted":
            pending.accepted = True
            pending.accepted_event.set()
        elif frame_type == "event":
            self._deliver_event(call_id, pending, frame)
        elif frame_type in {"event_start", "event_chunk", "event_end"}:
            event = frame.get("event")
            if "event_chunks_v1" not in self._negotiated_capabilities:
                self._protocol_failure(call_id, "Unnegotiated forwarded event chunks")
            elif frame_type == "event_start":
                if not isinstance(event, str) or not event:
                    self._protocol_failure(call_id, "Malformed forwarded event start")
                else:
                    self._accept_result_start(call_id, frame, event=event)
            elif frame_type == "event_chunk":
                self._accept_result_chunk(call_id, frame, is_event=True)
            else:
                self._accept_result_end(call_id, frame, is_event=True)
        elif frame_type == "result":
            if pending.assembly is not None:
                self._protocol_failure(call_id, "Unexpected unchunked result")
                return
            result = frame.get("result")
            if not isinstance(result, dict):
                self._protocol_failure(call_id, "Forwarded result must be an object")
                return
            pending.remote_outcome = True
            if not pending.future.done():
                pending.future.set_result(result)
        elif frame_type == "result_start":
            if "result_chunks_v1" not in self._negotiated_capabilities:
                self._protocol_failure(call_id, "Unnegotiated forwarded result chunks")
            else:
                self._accept_result_start(call_id, frame)
        elif frame_type == "result_chunk":
            if "result_chunks_v1" not in self._negotiated_capabilities:
                self._protocol_failure(call_id, "Unnegotiated forwarded result chunks")
            else:
                self._accept_result_chunk(call_id, frame)
        elif frame_type == "result_end":
            if "result_chunks_v1" not in self._negotiated_capabilities:
                self._protocol_failure(call_id, "Unnegotiated forwarded result chunks")
            else:
                self._accept_result_end(call_id, frame)
        elif frame_type == "error":
            pending.remote_outcome = True
            if pending.future.done():
                return
            self._pop_pending(call_id)
            pending.future.set_exception(
                ForwardedDeliveryError(
                    str(frame.get("message") or "Forwarded call failed"),
                    str(frame.get("delivery_state") or "accepted_unknown"),
                    executor_id=str(frame.get("executor_id") or self.executor_id),
                    generation=frame.get("generation")
                    if isinstance(frame.get("generation"), int)
                    else None,
                    owner_id=str(frame.get("owner_id") or self.owner_id),
                    epoch=frame.get("epoch") if isinstance(frame.get("epoch"), int) else self.epoch,
                    code=str(frame.get("code") or "executor_delivery_failure"),
                    retry_after=float(frame["retry_after"])
                    if isinstance(frame.get("retry_after"), (int, float))
                    else None,
                    executor_instance_id=frame.get("executor_instance_id")
                    if isinstance(frame.get("executor_instance_id"), str)
                    else (self.executor_instance_id if pending.accepted else None),
                )
            )

    async def _receive_loop(self) -> None:
        termination_reason = "event_queue_overflow"
        try:
            receiver_ws = self._ws
            assert receiver_ws is not None
            async for raw in receiver_ws:
                await self._handle_frame(receiver_ws, raw)
                # Hold no handled frame while waiting for the next one.
                del raw
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            termination_reason = type(exc).__name__
        else:
            termination_reason = "peer_closed"
        finally:
            current_task = asyncio.current_task()
            # Unregistered before they are cancelled: the bridge that would carry
            # their cancel frames is gone.
            program_tasks = [
                task
                for task in self._program_tool_call_tasks.values()
                if task is not current_task and not task.done()
            ]
            self._program_tool_call_tasks.clear()
            for request_id in tuple(self._program_call_transfers):
                self._drop_program_call_transfer(request_id)
            for task in program_tasks:
                task.cancel()
            if program_tasks:
                await asyncio.gather(*program_tasks, return_exceptions=True)
            abandoned = tuple(self._pending)
            if abandoned:
                _logger.warning(
                    "bridge client: receive loop ended with in-flight calls",
                    extra={
                        "extra_data": {
                            "executor_id": self.executor_id,
                            "owner_id": self.owner_id,
                            "epoch": self.epoch,
                            "in_flight_calls": len(abandoned),
                            "reason": termination_reason,
                        }
                    },
                )
            for call_id in abandoned:
                pending = self._pop_pending(call_id)
                if pending is None:
                    continue
                if not pending.future.done():
                    pending.future.set_exception(
                        ForwardedDeliveryError(
                            "Controller bridge disconnected",
                            "accepted_unknown" if pending.submitted else "not_sent",
                            executor_id=self.executor_id,
                            owner_id=self.owner_id,
                            epoch=self.epoch,
                            executor_instance_id=(
                                self.executor_instance_id if pending.accepted else None
                            ),
                        )
                    )
            if self._ws is receiver_ws:
                self._connected = False

    def _capacity_error(self, reason: str) -> ForwardedDeliveryError:
        _logger.warning(
            "bridge client: admission capacity exhausted",
            extra={
                "extra_data": {
                    "executor_id": self.executor_id,
                    "owner_id": self.owner_id,
                    "epoch": self.epoch,
                    "reason": reason,
                    "in_flight_calls": len(self._pending),
                    "queued_calls": len(self._admission_waiters),
                }
            },
        )
        return ForwardedDeliveryError(
            "Executor bridge capacity exhausted",
            "not_sent",
            code="executor_bridge_capacity",
            executor_id=self.executor_id,
            owner_id=self.owner_id,
            epoch=self.epoch,
            retry_after=0.1,
        )

    def _check_admission_open(self) -> None:
        if self._closing or self._retiring:
            raise ForwardedDeliveryError(
                "Controller bridge is closed or retired",
                "not_sent",
                executor_id=self.executor_id,
                owner_id=self.owner_id,
                epoch=self.epoch,
            )

    async def _wait_for_capacity(self) -> None:
        self._check_admission_open()
        if len(self._pending) < BRIDGE_MAX_CALLS and not self._admission_waiters:
            return
        if len(self._admission_waiters) >= BRIDGE_MAX_QUEUED_CALLS:
            raise self._capacity_error("queue_full")
        waiter = object()
        self._admission_waiters.append(waiter)
        try:
            async with asyncio.timeout(BRIDGE_QUEUE_TIMEOUT_SECONDS):
                while True:
                    self._check_admission_open()
                    if (
                        self._admission_waiters[0] is waiter
                        and len(self._pending) < BRIDGE_MAX_CALLS
                    ):
                        return
                    self._admission_changed.clear()
                    await self._admission_changed.wait()
        except TimeoutError as exc:
            raise self._capacity_error("queue_timeout") from exc
        finally:
            self._admission_waiters.remove(waiter)
            self._admission_changed.set()

    async def _start_call(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        timeout: float,
        before_send: Any | None = None,
    ) -> tuple[str, _PendingCall]:
        await self._wait_for_capacity()
        # Admission and reservation have no intervening await, so a newly
        # arriving call cannot take the slot granted to the FIFO head.
        call_id = uuid.uuid4().hex
        pending = _PendingCall(future=asyncio.get_running_loop().create_future())
        self._pending[call_id] = pending
        before_send_failed = False

        async def check_send_fence() -> None:
            nonlocal before_send_failed
            if before_send is None:
                return
            try:
                await before_send(self.executor_id, self.executor_instance_id)
            except (asyncio.CancelledError, Exception):
                before_send_failed = True
                raise

        call_frame = {
            "type": "call",
            "call_id": call_id,
            "operation": operation,
            "payload": payload,
            "timeout_seconds": timeout,
        }
        try:
            # Every wait until the dispatching write ends when the call settles.
            async with _SettlementScope(pending.future):
                try:
                    await self._ensure_open()
                except ForwardedDeliveryError:
                    raise
                except Exception as exc:
                    raise ForwardedDeliveryError(str(exc), "not_sent") from exc
                # The call's frames go only to the socket it was admitted on.
                pending.ws = self._ws
                await self._submit_call(
                    call_id,
                    pending,
                    call_frame,
                    before_send=check_send_fence if before_send is not None else None,
                )
        except _CallSettled:
            # The owner's reply, a disconnect or close() settled the call while
            # it was being submitted; the caller reads that outcome.
            return call_id, pending
        except asyncio.CancelledError:
            self._abandon_call(call_id, pending)
            raise
        except Exception as exc:
            # A failed dispatching write stays to be reconciled, so it is not
            # cancelled; a partial chunked request is.
            self._abandon_call(call_id, pending, cancel_dispatched=False)
            # Guard rejection is not an ambiguous socket submission.
            if before_send_failed:
                raise
            if isinstance(exc, ForwardedDeliveryError) and exc.delivery_state == "not_sent":
                raise
            raise ForwardedDeliveryError(
                "Bridge call submission outcome is unknown",
                "accepted_unknown"
                if pending.submitted and not _bridge_write_was_rejected(exc)
                else "not_sent",
                executor_id=self.executor_id,
                owner_id=self.owner_id,
                epoch=self.epoch,
                executor_instance_id=(None),
            ) from exc
        return call_id, pending

    def _release_call(self, call_id: str, pending: _PendingCall) -> None:
        """Free a caller's admission slot; callers run this synchronously when they leave."""

        self._pop_pending(call_id)
        # The caller lets go: events it did not read are released, even those
        # a successful call kept after leaving the connection.
        self._drop_queued_large_events(pending)
        if pending.future.done() and not pending.future.cancelled():
            # The receiver may have settled the call after the caller stopped
            # waiting; the caller's own outcome replaces that one.
            pending.future.exception()

    async def rpc_call(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float | None = None,
        *,
        before_send: Any | None = None,
        stable_call_id: str | None = None,
        replay_safe: bool = False,
        _retry_attempted: bool = False,
    ) -> dict[str, Any]:
        if replay_safe:
            from cognis.executor.unary_dedup import is_replay_safe_unary_method

            if not is_replay_safe_unary_method(method):
                raise ValueError("Replay-safe unary RPC requires an allowlisted method")
            stable_call_id = stable_call_id or uuid.uuid4().hex
        effective_timeout = timeout or 300.0
        call_id, pending = await self._start_call(
            "rpc",
            {
                "method": method,
                "params": params,
                "stable_call_id": stable_call_id,
                "replay_safe": replay_safe,
            },
            timeout=effective_timeout,
            before_send=before_send,
        )
        can_replay = replay_safe and bool(stable_call_id) and not _retry_attempted
        try:
            return await asyncio.wait_for(pending.future, timeout=effective_timeout + 1)
        except ForwardedDeliveryError as exc:
            if not can_replay or exc.delivery_state != "accepted_unknown":
                raise
        except TimeoutError as exc:
            error = ForwardedDeliveryError(
                "Forwarded RPC timed out",
                "accepted_unknown" if pending.submitted else "not_sent",
                executor_id=self.executor_id,
                owner_id=self.owner_id,
                epoch=self.epoch,
                executor_instance_id=(self.executor_instance_id if pending.accepted else None),
            )
            if not can_replay or error.delivery_state != "accepted_unknown":
                raise error from exc
        finally:
            # Synchronous, so a second cancellation cannot skip it; a timed-out
            # or cancelled call that was written gets a cancel frame.
            self._abandon_call(call_id, pending)
        # Replay with the same stable ID after this attempt released its slot.
        return await self.rpc_call(
            method,
            params,
            timeout,
            before_send=before_send,
            stable_call_id=stable_call_id,
            replay_safe=True,
            _retry_attempted=True,
        )

    async def list_tools(self) -> list[dict[str, Any]]:
        self.tool_catalog_notified = False
        result = await self.rpc_call(
            "tool.list",
            {},
            replay_safe=True,
        )
        self.tool_catalog_notified = result.get("catalog_notifications") is True
        return list(result.get("tools") or [])

    async def fetch_tool_result(
        self, call_id: str, *, timeout: float = 30.0, scope: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Forward an outcome lookup so HA turns can reconcile after reconnects.

        The owner controller relays this to the executor, whose reply carries the
        authoritative ``executor_instance_id`` the caller must verify.
        """

        result = await self.rpc_call(
            "tool.result_fetch",
            {"call_id": call_id, **({"scope": scope} if scope is not None else {})},
            timeout=timeout,
            replay_safe=True,
        )
        return result if isinstance(result, dict) else {}

    async def tool_execute(
        self,
        tool_call: ToolCall,
        timeout_seconds: int | None = None,
        output_chunk_callback: Any | None = None,
        before_send: Any | None = None,
        on_sent: Any | None = None,
    ) -> ToolResult:
        timeout = float(timeout_seconds or 300)
        if tool_call.name == "python_execute":
            if not await self.prepare_program_runtime():
                return ToolResult(
                    output="The selected executor bridge does not support governed program RPC.",
                    is_error=True,
                    metadata={"code": "program_rpc_unavailable"},
                )
            metadata = tool_call.runtime_metadata
            binding_data = metadata.get("program_runtime") if isinstance(metadata, dict) else None
            try:
                binding = ProgramRuntimeBinding.model_validate(binding_data)
            except Exception:
                return ToolResult(
                    output="Program runtime identity is missing or invalid.",
                    is_error=True,
                    metadata={"code": "program_runtime_context_invalid"},
                )
            if (
                binding.executor_id != self.executor_id
                or binding.executor_instance_id != self.executor_instance_id
                or binding.program_id != tool_call.call_id
            ):
                return ToolResult(
                    output="Program runtime is not bound to this executor process and call.",
                    is_error=True,
                    metadata={"code": "program_runtime_context_invalid"},
                )
        call_id, pending = await self._start_call(
            "tool",
            {"tool_call": tool_call.model_dump(mode="json")},
            timeout=timeout,
            before_send=before_send,
        )
        self._tool_bridge_ids[tool_call.executor_call_id] = call_id
        accepted_task: asyncio.Task[bool] | None = None
        try:
            if on_sent is not None:
                accepted_task = asyncio.create_task(pending.accepted_event.wait())
                accepted_done, _ = await asyncio.wait(
                    cast(set[asyncio.Future[Any]], {accepted_task, pending.future}),
                    timeout=timeout + 1,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if accepted_task in accepted_done:
                    await on_sent(self.executor_id, self.executor_instance_id)
                elif pending.future in accepted_done:
                    accepted_task.cancel()
                    await asyncio.gather(accepted_task, return_exceptions=True)
                    # Propagate an early bridge error/result before entering the
                    # normal progress loop. No physical acceptance was confirmed.
                    return ToolResult.model_validate(await pending.future)
                else:
                    raise ForwardedDeliveryError(
                        "Forwarded tool acceptance timed out",
                        "accepted_unknown" if pending.submitted else "not_sent",
                        executor_id=self.executor_id,
                        owner_id=self.owner_id,
                        epoch=self.epoch,
                        executor_instance_id=None,
                    )
            while not pending.future.done() or not pending.events.empty():
                try:
                    entry = await self._next_event(pending, timeout + 1)
                except TimeoutError:
                    raise ForwardedDeliveryError(
                        "Forwarded tool timed out",
                        "accepted_unknown" if pending.submitted else "not_sent",
                        executor_id=self.executor_id,
                        owner_id=self.owner_id,
                        epoch=self.epoch,
                        executor_instance_id=(
                            self.executor_instance_id if pending.accepted else None
                        ),
                    ) from None
                if entry is not None:
                    payload = self._take_event(pending, entry)
                    del entry
                    if output_chunk_callback is not None:
                        with contextlib.suppress(Exception):
                            await output_chunk_callback(
                                payload.get("chunk", ""), payload.get("stream")
                            )
            return ToolResult.model_validate(await pending.future)
        finally:
            # Release synchronously: an await here could be interrupted by a
            # second cancellation before the slot is returned. A call that ends
            # unsettled (timeout, cancellation) gets a cancel frame.
            self._abandon_call(call_id, pending)
            self._tool_bridge_ids.pop(tool_call.executor_call_id, None)
            if accepted_task is not None and not accepted_task.done():
                accepted_task.cancel()

    async def cancel_call(self, call_id: str) -> None:
        bridge_id = self._tool_bridge_ids.get(call_id)
        pending = self._pending.get(bridge_id) if bridge_id is not None else None
        if bridge_id is None:
            # A replacement bridge has no requester-local bridge ID. Cancel by
            # the stable executor call ID through the physical connection.
            with contextlib.suppress(Exception):
                await self.rpc_call("tool.cancel", {"call_id": call_id}, timeout=10.0)
            return
        if pending is None or pending.future.done():
            return
        # The canceller's context decides whether accepted task work may be
        # cancelled; the caller's later unwinding queues nothing more.
        self._queue_cleanup(bridge_id, pending, context=contextvars.copy_context())
        pending.future.cancel()

    async def request_background(
        self, call_id: str, *, timeout: float = TOOL_BACKGROUND_RPC_TIMEOUT_SECONDS
    ) -> ToolBackgroundRequestOutcome:
        """Ask the owning replica's executor to move a running tool call to background."""

        result = await self.rpc_call("tool.background", {"call_id": call_id}, timeout=timeout)
        return parse_tool_background_rpc_result(result)

    async def llm_complete_stream(
        self,
        request_id: str,
        messages: list[dict[str, Any]],
        model: str,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        call_id, pending = await self._start_call(
            "inference",
            {
                "request_id": request_id,
                "messages": messages,
                "model": model,
                "kwargs": kwargs,
            },
            timeout=300.0,
        )
        emitted = False
        try:
            while not pending.future.done() or not pending.events.empty():
                entry: _QueuedEvent | None = None
                timed_out = False
                try:
                    entry = await self._next_event(pending, BRIDGE_INFERENCE_EVENT_TIMEOUT_SECONDS)
                except TimeoutError:
                    timed_out = True
                if timed_out:
                    # Release before the terminal item: a consumer that keeps
                    # the generator must not keep the call's slot or delay its
                    # cancel.
                    self._abandon_call(call_id, pending)
                    yield {
                        "error": "Forwarded inference timed out",
                        "mid_stream_failure": emitted,
                    }
                    return
                if entry is None:
                    continue
                emitted = True
                payload = self._take_event(pending, entry)
                del entry
                if payload.get("error") or payload.get("done"):
                    # The executor's last item: its stream is over, which is the
                    # owner's answer for this call. Release the slot before the
                    # consumer sees it, because the consumer may stop here.
                    pending.remote_outcome = True
                    self._abandon_call(call_id, pending)
                    yield payload
                    return
                yield payload
            await pending.future
        except ForwardedDeliveryError as exc:
            self._abandon_call(call_id, pending)
            yield {
                "error": str(exc),
                "delivery_state": exc.delivery_state,
                "mid_stream_failure": emitted,
            }
        finally:
            # Synchronous: a consumer cancelled again must not skip the release.
            self._abandon_call(call_id, pending)

    async def close(self) -> None:
        self._closing = True
        self._admission_changed.set()
        drain_task = self._drain_task
        self._drain_task = None
        if drain_task is not None and drain_task is not asyncio.current_task():
            drain_task.cancel()
        receiver = self._receiver
        if receiver is not None and receiver is not asyncio.current_task():
            receiver.cancel()
        ws = self._ws
        self._ws = None
        opening_ws = self._opening_ws
        self._opening_ws = None
        self._connected = False
        if self._pending:
            _logger.warning(
                "bridge client: closing proxy with in-flight calls",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        "owner_id": self.owner_id,
                        "epoch": self.epoch,
                        "in_flight_calls": len(self._pending),
                    }
                },
            )
        for call_id in tuple(self._pending):
            pending = self._pop_pending(call_id)
            if pending is None:
                continue
            if not pending.future.done():
                pending.future.set_exception(
                    ForwardedDeliveryError(
                        "Controller bridge closed",
                        "accepted_unknown" if pending.submitted else "not_sent",
                        executor_id=self.executor_id,
                        owner_id=self.owner_id,
                        epoch=self.epoch,
                        executor_instance_id=(
                            self.executor_instance_id if pending.accepted else None
                        ),
                    )
                )
        self._tool_bridge_ids.clear()
        for request_id in tuple(self._program_call_transfers):
            self._drop_program_call_transfer(request_id)
        if opening_ws is not None and opening_ws is not ws:
            # Taken from its opener, so close() alone owns it. Closed before any
            # other wait here, bounded and aborted if this close is interrupted.
            await self._close_unpublished(opening_ws)
        # Closing drops every call on the owner, so queued cancels are moot. A
        # cleanup write blocked on the socket holds the send lock; stop it
        # before the socket closes.
        while not self._cleanup_queue.empty():
            self._cleanup_queue.get_nowait()
        cleanup_worker = self._cleanup_worker
        self._cleanup_worker = None
        if cleanup_worker is not None and cleanup_worker is not asyncio.current_task():
            cleanup_worker.cancel()
            await asyncio.gather(cleanup_worker, return_exceptions=True)
        if ws is not None:
            await ws.close()
        if receiver is not None and receiver is not asyncio.current_task():
            await asyncio.gather(receiver, return_exceptions=True)
        if drain_task is not None and drain_task is not asyncio.current_task():
            await asyncio.gather(drain_task, return_exceptions=True)

    async def background_shell_status(self, *, include_completed: bool = False) -> dict[str, Any]:
        """Share concurrent status reads while this proxy accepts new calls."""
        self._check_admission_open()
        return await self._shell_status_reads.read(include_completed=include_completed)

    async def _fetch_background_shell_status(self, include_completed: bool) -> dict[str, Any]:
        from cognis.providers.executor.shell_status import bind_shell_status

        result = await self.rpc_call(
            "shell.background_status",
            {"include_completed": include_completed},
            replay_safe=True,
        )
        return bind_shell_status(result, self.executor_id)

    async def background_shell_stop(
        self, *, shell_id: str, conversation_id: str, incarnation: str
    ) -> dict[str, Any]:
        """Stop one background shell on the forwarded executor; never replayed."""
        self._check_admission_open()
        try:
            return await self.rpc_call(
                "shell.background_stop",
                {
                    "shell_id": shell_id,
                    "conversation_id": conversation_id,
                    "incarnation": incarnation,
                },
                timeout=15.0,
            )
        except ForwardedDeliveryError as exc:
            # The owning controller relays an executor JSON-RPC error as a
            # terminal frame with the numeric code as a string; surface it as
            # the same error a direct connection raises.
            if exc.delivery_state.value == "terminal" and exc.code == "-32601":
                from cognis.providers.executor.websocket import ExecutorRPCError

                raise ExecutorRPCError(-32601, str(exc)) from exc
            raise

    async def file_digests(self, *, paths: list[str]) -> dict[str, Any]:
        """Read-only SHA-256 of regular files on the forwarded executor."""
        self._check_admission_open()
        return await self.rpc_call("fs.digest", {"paths": list(paths)}, replay_safe=True)

    async def lsp_status(self) -> dict[str, Any]:
        return await self.rpc_call(
            "lsp.status",
            {},
            replay_safe=True,
        )

    async def isolated_rpc_call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        return await self.rpc_call(method, params, timeout=timeout)

    async def llm_discover_models(
        self,
        *,
        preset: str,
        base_url: str,
        api_key: str = "",
        provider_id: str | None = None,
        owner_email: str | None = None,
        aws_config: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        result = await self.rpc_call(
            "llm.discover_models",
            {
                "preset": preset,
                "base_url": base_url,
                "api_key": api_key,
                "provider_id": provider_id,
                "owner_email": owner_email,
                **({"aws_config": aws_config} if aws_config else {}),
            },
            timeout=30,
        )
        return [dict(item) for item in result.get("models", []) if isinstance(item, dict)]

    async def local_model_status(self) -> OllamaRuntimeStatus:
        return OllamaRuntimeStatus.model_validate(
            await self.rpc_call(
                "local_model.status",
                {},
                timeout=30,
                replay_safe=True,
            )
        )

    async def local_model_show(self, runtime_name: str) -> dict[str, Any]:
        return await self.rpc_call(
            "local_model.show",
            {"runtime_name": runtime_name},
            timeout=30,
            replay_safe=True,
        )

    async def local_model_operation_start(
        self, request: OllamaRuntimeStartRequest
    ) -> OllamaRuntimeOperationStatus:
        return OllamaRuntimeOperationStatus.model_validate(
            await self.rpc_call(
                "local_model.operation.start",
                request.model_dump(mode="json"),
                timeout=30,
            )
        )

    async def local_model_operation_status(self, operation_id: str) -> OllamaRuntimeOperationStatus:
        return OllamaRuntimeOperationStatus.model_validate(
            await self.rpc_call(
                "local_model.operation.status",
                {"operation_id": operation_id},
                timeout=15,
            )
        )

    async def local_model_operation_cancel(self, operation_id: str) -> dict[str, Any]:
        return await self.rpc_call(
            "local_model.operation.cancel",
            {"operation_id": operation_id},
            timeout=30,
        )

    async def oauth_loopback_start(self, **params: Any) -> dict[str, Any]:
        return await self.rpc_call("oauth.loopback_start", params)

    async def oauth_loopback_stop(self, *, listener_id: str) -> dict[str, Any]:
        return await self.rpc_call("oauth.loopback_stop", {"listener_id": listener_id})
