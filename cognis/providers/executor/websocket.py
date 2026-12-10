"""WebSocket-based remote executor provider and connection."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any, cast

from prometheus_client import Counter, Gauge, Histogram
from sqlalchemy import select
from starlette.websockets import WebSocket, WebSocketDisconnect

from cognis import json_codec as json
from cognis.core.executor_connection_ownership import (
    EXECUTOR_CONNECTION_LEASE_TTL_SECONDS,
    ExecutorConnectionOwner,
)
from cognis.executor_transport import (
    CHUNKED_JSON_PROTOCOL,
    EXECUTOR_WS_MAX_MESSAGE_BYTES,
    JSONMessageReceiver,
    JSONMessageSender,
)
from cognis.logging import get_logger
from cognis.models.config import ProviderHealth
from cognis.models.executor_calls import normalize_executor_call_snapshot
from cognis.models.executor_resources import normalize_executor_resource_snapshot
from cognis.models.local_models import (
    OllamaRuntimeOperationStatus,
    OllamaRuntimeStartRequest,
    OllamaRuntimeStatus,
)
from cognis.models.program import ProgramRuntimeBinding
from cognis.models.tool import (
    ExecutorCapabilities,
    ExecutorConfig,
    ExecutorHandle,
    ToolCall,
    ToolResult,
)
from cognis.ownership import is_shared_owner_email
from cognis.providers.base import ToolOutputChunkCallback
from cognis.providers.circuit_breaker import CircuitBreaker, CircuitBreakerError
from cognis.providers.executor.delivery import DeliveryState, ExecutorDeliveryError
from cognis.providers.executor.forwarding import ForwardedExecutorConnection
from cognis.providers.executor.program_rpc import program_rpc_key, program_rpc_key_from_params
from cognis.providers.executor.shell_status import ShellStatusReads
from cognis.store.coordination import DatabaseLeaseStore, Lease, database_now_expression
from cognis.store.models import CoordinationLeaseRow, ExecutorRow, executor_observed_tools_deferred
from cognis.tools.executor.lsp.runtime import (
    LSP_STATUS_CAPABILITY,
    LSPStatusReport,
    build_lsp_unavailable_report,
)
from cognis.tools.registry import (
    TOOL_BACKGROUND_RPC_TIMEOUT_SECONDS,
    ToolBackgroundRequestOutcome,
    parse_tool_background_rpc_result,
)

_logger = get_logger(__name__)

SELF_OWNED_MISSING_CONNECTION_GRACE_SECONDS = 5.0


def _inference_chunk_timeout_seconds() -> float:
    """Max inter-chunk wait for executor-routed inference streams.

    Executors forward provider liveness markers as chunks, so a healthy
    provider produces at least one chunk per liveness event even during long
    reasoning phases. This timeout is a dead-man's switch for a genuinely
    stalled executor/provider, not a policy limit — the previous hard-coded
    120s killed long thinking phases whose liveness chunks were filtered.
    """
    raw = os.environ.get("COGNIS_EXECUTOR_INFERENCE_CHUNK_TIMEOUT_SECONDS", "300")
    try:
        value = float(raw)
    except ValueError:
        return 300.0
    return value if value > 0 else 300.0


# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------

EXECUTOR_WS_CONNECTIONS = Gauge(
    "cognis_executor_ws_connections_active",
    "Currently connected remote executors",
)
EXECUTOR_WS_RPC_DURATION = Histogram(
    "cognis_executor_ws_rpc_duration_seconds",
    "WebSocket RPC call duration",
    labelnames=("method",),
)
EXECUTOR_WS_RPC_ERRORS = Counter(
    "cognis_executor_ws_rpc_errors_total",
    "WebSocket RPC errors",
    labelnames=("method", "error_type"),
)
EXECUTOR_WS_RECONNECTIONS = Counter(
    "cognis_executor_ws_reconnections_total",
    "Executor reconnection events",
)
EXECUTOR_BRIDGE_FAILURES = Counter(
    "cognis_executor_bridge_failures_total",
    "Forwarded executor bridge operation failures by delivery certainty",
    labelnames=("operation", "delivery_state", "reason"),
)

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

_RPC_TIMEOUT_SECONDS = 300  # default per-call timeout
_HEARTBEAT_INTERVAL = 15  # seconds between executor heartbeats
_HEARTBEAT_TIMEOUT = 45  # mark unhealthy after this many seconds
_LSP_STATUS_TIMEOUT_SECONDS = 5.0
_RESOURCE_SNAPSHOT_DISPATCH_INTERVAL_SECONDS = 30.0
_RESOURCE_SNAPSHOT_MAX_NODES = 256
_RESOURCE_SNAPSHOT_MAX_DEPTH = 8
_RESOURCE_SNAPSHOT_MAX_STRING_LENGTH = 512
_LOCAL_MODEL_NOTIFICATION_MAX_PENDING = 256
_OWNED_CALLBACK_POLL_SECONDS = 0.25
_CONNECTION_DIRECTORY_REFRESH_SLICE_SECONDS = 1.0
_TOOL_PROGRESS_MAX_PENDING_PER_CALL = 64
_INFERENCE_EVENT_QUEUE_MAX_PENDING = 128
_PHYSICAL_CANCEL_SEND_TIMEOUT_SECONDS = 1.0
_MIN_RECONNECT_RETRY_BUDGET_SECONDS = 900.0
_RECONNECT_RETRY_BUDGET_ENV = "COGNIS_EXECUTOR_RECONNECT_RETRY_BUDGET_SECONDS"
_MAX_RETIRING_FORWARDED_PROXIES = 64
_MAX_RETIRING_FORWARDED_PROXIES_PER_EXECUTOR = 4


def executor_reconnect_retry_budget_seconds() -> float:
    """Return the same-executor reconnect wait budget for transient drops."""

    raw = os.environ.get(_RECONNECT_RETRY_BUDGET_ENV)
    if raw is None or not raw.strip():
        return _MIN_RECONNECT_RETRY_BUDGET_SECONDS
    try:
        configured = float(raw)
    except ValueError:
        _logger.warning(
            "executor_ws: invalid reconnect retry budget, using minimum",
            extra={
                "extra_data": {
                    "env_var": _RECONNECT_RETRY_BUDGET_ENV,
                    "value": raw,
                    "minimum_seconds": _MIN_RECONNECT_RETRY_BUDGET_SECONDS,
                }
            },
        )
        return _MIN_RECONNECT_RETRY_BUDGET_SECONDS
    return max(_MIN_RECONNECT_RETRY_BUDGET_SECONDS, configured)


def _resource_snapshot_payload_is_bounded(value: dict[str, Any]) -> bool:
    """Reject oversized/deep notification payloads before scheduling persistence."""

    stack: list[tuple[Any, int]] = [(value, 0)]
    nodes = 0
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > _RESOURCE_SNAPSHOT_MAX_NODES or depth > _RESOURCE_SNAPSHOT_MAX_DEPTH:
            return False
        if isinstance(current, dict):
            if len(current) > _RESOURCE_SNAPSHOT_MAX_NODES:
                return False
            for key, item in current.items():
                if not isinstance(key, str) or len(key) > _RESOURCE_SNAPSHOT_MAX_STRING_LENGTH:
                    return False
                stack.append((item, depth + 1))
        elif isinstance(current, list):
            if len(current) > _RESOURCE_SNAPSHOT_MAX_NODES:
                return False
            stack.extend((item, depth + 1) for item in current)
        elif isinstance(current, str):
            if len(current) > _RESOURCE_SNAPSHOT_MAX_STRING_LENGTH:
                return False
        elif current is not None and not isinstance(current, (bool, int, float)):
            return False
    return True


def _normalize_local_model_progress(value: dict[str, Any]) -> dict[str, Any] | None:
    """Allowlist and bound one managed-model progress notification."""

    operation_id = value.get("operation_id")
    phase = value.get("phase")
    progress_seq = value.get("progress_seq")
    progress_bytes = value.get("progress_bytes")
    if (
        not isinstance(operation_id, str)
        or not operation_id
        or len(operation_id) > 128
        or not isinstance(phase, str)
        or len(phase) > 120
        or isinstance(progress_seq, bool)
        or not isinstance(progress_seq, int)
        or progress_seq < 0
        or progress_seq > 2**63 - 1
        or isinstance(progress_bytes, bool)
        or not isinstance(progress_bytes, int)
        or progress_bytes < 0
        or progress_bytes > 2**63 - 1
    ):
        return None
    return {
        "operation_id": operation_id,
        "phase": phase,
        "progress_seq": progress_seq,
        "progress_bytes": progress_bytes,
    }


def _normalize_local_model_completion(value: dict[str, Any]) -> dict[str, Any] | None:
    """Allowlist and bound one managed-model terminal notification."""

    operation_id = value.get("operation_id")
    state = value.get("state")
    if (
        not isinstance(operation_id, str)
        or not operation_id
        or len(operation_id) > 128
        or state not in {"succeeded", "failed", "cancelled"}
    ):
        return None
    normalized: dict[str, Any] = {"operation_id": operation_id, "state": state}
    for key in ("message", "error"):
        item = value.get(key)
        if isinstance(item, str) and item:
            normalized[key] = item[:512]
    return normalized


def _transient_executor_output(
    *,
    executor_id: str,
    code: str,
    same_executor_reconnected: bool | None = None,
    auto_retried: bool | None = None,
    auto_retry_skipped_reason: str | None = None,
) -> str:
    if code == "executor_circuit_open":
        base = f"Executor '{executor_id}' circuit breaker is open."
    else:
        base = f"Executor '{executor_id}' disconnected during tool execution."
    details: list[str] = []
    if same_executor_reconnected is True:
        details.append("The same executor reconnected.")
    elif same_executor_reconnected is False:
        details.append("The same executor did not reconnect within the retry budget.")
    if auto_retried is True:
        details.append("The controller retried the call on the same executor.")
    elif auto_retried is False:
        if auto_retry_skipped_reason == "tool_not_idempotent":
            details.append(
                "The tool was not retried automatically because it may have side effects."
            )
        elif auto_retry_skipped_reason == "same_executor_reconnect_timeout":
            details.append("The tool was not retried automatically because reconnect timed out.")
        else:
            details.append("The tool was not retried automatically.")
    if auto_retry_skipped_reason == "dispatch_attempt_limit":
        details.append(f"Check that executor '{executor_id}' is active, then retry the tool.")
    if not details:
        details.append("The controller may retry this call on the same executor if it is safe.")
    return f"{base} {' '.join(details)}"


class ExecutorDisconnectedError(ExecutorDeliveryError):
    """Raised when the executor WebSocket is not connected."""


class ExecutorRPCError(RuntimeError):
    """Raised when the executor returns a JSON-RPC error."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class _PreSendDispatchError(RuntimeError):
    """Wrap a controller-local dispatch-fence failure for breaker filtering."""


def _write_was_rejected(exc: Exception) -> bool:
    """Return whether the local WebSocket stack rejected a write before transport."""

    return isinstance(exc, RuntimeError) and 'Cannot call "send" once' in str(exc)


# ---------------------------------------------------------------------------
# WebSocketExecutorConnection
# ---------------------------------------------------------------------------


class WebSocketExecutorConnection:
    """``ExecutorConnection`` implementation over a real WebSocket.

    Uses JSON-RPC 2.0 with correlation-based request/response.  A background
    receiver task reads all incoming messages and dispatches responses to
    pending ``asyncio.Future`` objects, and notifications to registered
    callbacks.
    """

    # rpc_call awaits before_send before it writes the request, so no tool call
    # reaches the executor before its dispatch binding is committed.
    binds_dispatch_before_send = True

    def __init__(
        self,
        ws: WebSocket,
        executor_id: str,
        capabilities: ExecutorCapabilities,
        breaker: CircuitBreaker | None = None,
        *,
        connection_owner: ExecutorConnectionOwner | None = None,
        replay_connection_resolver: Callable[
            [str, WebSocketExecutorConnection, float],
            Awaitable[WebSocketExecutorConnection | None],
        ]
        | None = None,
        tool_call_started: Callable[[], bool] | None = None,
        tool_call_finished: Callable[[], None] | None = None,
    ) -> None:
        self._ws = ws
        self.executor_id = executor_id
        self.capabilities = capabilities
        self.breaker = breaker or CircuitBreaker(
            failure_threshold=5,
            recovery_timeout=30.0,
            name=f"executor.websocket:{executor_id}",
            should_trip=lambda exc: (
                not isinstance(exc, (_PreSendDispatchError, ExecutorDisconnectedError))
            ),
        )
        self.connection_owner = connection_owner
        self.executor_instance_id: str | None = None
        self._replay_connection_resolver = replay_connection_resolver
        self._tool_call_started = tool_call_started
        self._tool_call_finished = tool_call_finished

        # Correlation tracking
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._queued_send_ids: set[str] = set()
        self._shell_status_reads = ShellStatusReads(self._fetch_background_shell_status)
        self._receiver_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._message_sender = JSONMessageSender(lambda payload: ws.send_text(payload))
        self._message_receiver = JSONMessageReceiver()

        # Heartbeat tracking
        self.last_heartbeat: datetime = datetime.now(UTC)
        self._connected = True
        self._tool_catalog: list[dict[str, Any]] | None = None
        self._tool_catalog_epoch = 0
        self._tool_catalog_lock = asyncio.Lock()
        self._tool_catalog_changed_callback: Callable[[str, str], None] | None = None
        self._close_code: int | None = None
        self._close_reason: str | None = None
        self._close_error_type: str | None = None

        # LLM inference streaming queues (request_id → queue)
        self._inference_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._inference_overflowed: set[str] = set()
        self._tool_chunk_callbacks: dict[str, ToolOutputChunkCallback] = {}
        self._tool_progress_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._tool_progress_overflowed: set[str] = set()
        self._program_tool_call_handlers: dict[
            tuple[str, str, str, str, str],
            Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        ] = {}
        self._program_tool_call_tasks: dict[str, asyncio.Task[Any]] = {}

        # Channel adapter notification callbacks (account_id → callback)
        self._channel_message_callbacks: dict[str, Any] = {}
        self._channel_status_callbacks: dict[str, Any] = {}
        self._background_shell_completed_callback: Any | None = None
        self._oauth_loopback_callback: Any | None = None
        self._resource_snapshot_callback: Any | None = None
        self._call_snapshot_callback: Any | None = None
        self._resource_snapshot_task: asyncio.Task[None] | None = None
        self._pending_resource_snapshot: dict[str, Any] | None = None
        self._resource_snapshot_last_dispatched_at: float | None = None
        self._local_model_progress_callback: Any | None = None
        self._local_model_completed_callback: Any | None = None
        self._heartbeat_callback: Any | None = None
        self._ownership_check_callback: Any | None = None
        self._owned_callback_dispatcher: Any | None = None
        self._owned_effect_dispatcher: Any | None = None
        self._ownership_deadline: float | None = None
        self._ownership_watchdog_task: asyncio.Task[None] | None = None
        self._ownership_closing = False
        self._ownership_closing_task: asyncio.Task[Any] | None = None
        self._notification_tasks: set[asyncio.Task[Any]] = set()
        self._local_model_notification_task: asyncio.Task[None] | None = None
        self._pending_local_model_progress: dict[str, dict[str, Any]] = {}

    @property
    def connected(self) -> bool:
        return self._connected

    def negotiate_message_transport(self, offered: Any) -> str | None:
        """Enable chunking only when the authenticated peer advertises support."""
        enabled = offered == CHUNKED_JSON_PROTOCOL
        self._message_sender.enabled = enabled
        self._message_receiver.enabled = enabled
        return CHUNKED_JSON_PROTOCOL if enabled else None

    async def _send_rpc_message(self, frame: dict[str, Any]) -> None:
        if self._message_sender.enabled:
            await self._message_sender.send(json.dumps(frame))
        else:
            # Older deployed executors continue to use their original wire format.
            await self._ws.send_json(frame)

    async def _answer_program_tool_call(self, request_id: str, params: dict[str, Any]) -> None:
        """Run reverse RPC outside the receive loop so nested RPC can progress."""
        task = asyncio.current_task()
        if task is not None:
            self._program_tool_call_tasks[request_id] = task
        key = program_rpc_key_from_params(params)
        handler = self._program_tool_call_handlers.get(key) if key is not None else None
        try:
            if handler is None:
                _logger.warning(
                    "executor_ws: program tool dispatch has no live invocation",
                    extra={
                        "extra_data": {
                            "executor_id": self.executor_id,
                            "registered_invocations": len(self._program_tool_call_handlers),
                        }
                    },
                )
                response = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32090,
                        "message": (
                            "Program tool dispatch is unavailable: this controller has no "
                            "live invocation for the program."
                        ),
                    },
                }
            else:
                try:
                    result = await handler(params)
                    # Executors before value_trust reject unknown ProgramToolValue fields.
                    if params.get("value_trust") is not True and isinstance(result, dict):
                        result = {key: value for key, value in result.items() if key != "trust"}
                    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _logger.warning(
                        "executor_ws: program tool dispatch failed",
                        extra={
                            "extra_data": {
                                "executor_id": self.executor_id,
                                "error_type": type(exc).__name__,
                            }
                        },
                    )
                    response = {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32090,
                            "message": f"Program tool dispatch failed ({type(exc).__name__}).",
                        },
                    }
            await self._ensure_current_ownership()
            await self._send_rpc_message(response)
        finally:
            if self._program_tool_call_tasks.get(request_id) is task:
                self._program_tool_call_tasks.pop(request_id, None)

    @property
    def epoch(self) -> int | None:
        return self.connection_owner.epoch if self.connection_owner is not None else None

    @property
    def tool_catalog_notified(self) -> bool:
        """Whether the current catalog is covered by the executor's change notifications."""
        return self._connected and self._tool_catalog is not None

    @property
    def program_full_results(self) -> bool:
        """Whether nested program results reach this executor complete.

        Requires an executor that advertised ``PROGRAM_FULL_RESULTS_PROTOCOL``.
        Connections without this property keep receiving the model-facing
        previews.
        """
        return self.capabilities.program_full_results is True

    @property
    def program_environments(self) -> bool:
        """Whether this executor advertised ``PROGRAM_ENVIRONMENTS_PROTOCOL``."""
        return self.capabilities.program_environments is True

    @property
    def close_metadata(self) -> dict[str, Any]:
        """Return bounded transport-close diagnostics for controller logs."""

        return {
            "close_code": self._close_code,
            "close_reason": self._close_reason,
            "error_type": self._close_error_type,
        }

    def start_receiver(self) -> None:
        """Start the background message receiver task."""
        if self._receiver_task is None or self._receiver_task.done():
            self._receiver_task = asyncio.create_task(
                self._receive_loop(), name=f"executor-rx-{self.executor_id}"
            )
            self._start_ownership_watchdog()

    def register_program_tool_call_handler(
        self,
        binding: ProgramRuntimeBinding,
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        """Register one callback bound to an executor and program execution."""
        if (
            binding.executor_id != self.executor_id
            or binding.executor_instance_id != self.executor_instance_id
        ):
            raise ValueError("Program callback executor identity does not match this connection.")
        self._program_tool_call_handlers[program_rpc_key(binding)] = handler

    def unregister_program_tool_call_handler(self, binding: ProgramRuntimeBinding) -> None:
        """Remove exactly one execution-scoped reverse-RPC callback."""
        self._program_tool_call_handlers.pop(program_rpc_key(binding), None)

    async def send_program_status(self, params: dict[str, Any]) -> None:
        """Notify the executor about an ordinary nested approval pause/resume."""
        await self._ensure_current_ownership()
        await self._send_rpc_message(
            {"jsonrpc": "2.0", "method": "program.status", "params": params}
        )

    async def wait_until_closed(self) -> None:
        """Block until the receiver loop finishes (connection closed)."""
        if self._receiver_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._receiver_task

    async def close(self, *, cause: str | None = None) -> None:
        """Close the connection and cancel the receiver."""
        self._connected = False
        if cause is not None and self._close_error_type is None:
            self._close_error_type = cause
        if self._receiver_task is not None and not self._receiver_task.done():
            self._receiver_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._receiver_task
        if (
            self._ownership_watchdog_task is not None
            and self._ownership_watchdog_task is not asyncio.current_task()
            and not self._ownership_watchdog_task.done()
        ):
            self._ownership_watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ownership_watchdog_task
        if self._resource_snapshot_task is not None and not self._resource_snapshot_task.done():
            self._resource_snapshot_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._resource_snapshot_task
        await self._terminate_pending("Executor connection closed")

    # ------------------------------------------------------------------
    # ExecutorConnection protocol
    # ------------------------------------------------------------------

    async def rpc_call(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float | None = None,
        *,
        before_send: Callable[[str, str | None], Awaitable[None]] | None = None,
        on_sent: Callable[[], Awaitable[None]] | None = None,
        stable_call_id: str | None = None,
        replay_safe: bool = False,
        _retry_attempted: bool = False,
    ) -> dict[str, Any]:
        """Send a JSON-RPC request and await the correlated response."""
        if method in {"executor.configure", "executor.mcp.retry"}:
            self._invalidate_tool_catalog()
        if not self._connected:
            raise ExecutorDisconnectedError(
                f"Executor {self.executor_id} is not connected",
                DeliveryState.NOT_SENT,
                code="executor_disconnected",
                executor_id=self.executor_id,
                retry_after=1.0,
            )
        await self._ensure_current_ownership()

        request_id = uuid.uuid4().hex
        request_params = dict(params)
        if replay_safe:
            from cognis.executor.unary_dedup import (
                UnaryDedupCache,
                is_replay_safe_unary_method,
            )

            if not is_replay_safe_unary_method(method):
                raise ValueError("Replay-safe unary RPC requires an allowlisted method")
            stable_call_id = stable_call_id or uuid.uuid4().hex
            request_params.update(
                {
                    "_cognis_replay_safe_unary": True,
                    "_cognis_unary_call_id": stable_call_id,
                    "_cognis_unary_payload_digest": UnaryDedupCache.digest(
                        {"method": method, "params": params}
                    ),
                }
            )
        request = {
            "jsonrpc": "2.0",
            "method": method,
            "params": request_params,
            "id": request_id,
        }
        if not self._message_sender.enabled:
            # Executors without chunked transport close the socket on a larger
            # message, which would also fail every other call on it.
            request_bytes = len(json.encode(request))
            if request_bytes > EXECUTOR_WS_MAX_MESSAGE_BYTES:
                raise ExecutorDeliveryError(
                    f"Executor request is {request_bytes / (1024 * 1024):.1f} MiB; executor "
                    f"{self.executor_id} accepts at most "
                    f"{EXECUTOR_WS_MAX_MESSAGE_BYTES // (1024 * 1024)} MiB per message "
                    "until it is updated to a version with chunked transport",
                    DeliveryState.NOT_SENT,
                    code="executor_message_too_large",
                    executor_id=self.executor_id,
                )

        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        self._queued_send_ids.add(request_id)

        effective_timeout = timeout or _RPC_TIMEOUT_SECONDS
        start = perf_counter()
        submitted = False
        send_attempted = False
        try:

            async def _do_call() -> dict[str, Any]:
                nonlocal send_attempted
                async with self._send_lock:
                    if not self._connected:
                        raise ExecutorDisconnectedError(
                            f"Executor {self.executor_id} is not connected",
                            DeliveryState.NOT_SENT,
                            code="executor_disconnected",
                            executor_id=self.executor_id,
                            retry_after=1.0,
                        )
                    if before_send is not None:
                        try:
                            await before_send(self.executor_id, self.executor_instance_id)
                        except Exception as exc:
                            raise _PreSendDispatchError() from exc
                    if not self._connected:
                        raise ExecutorDisconnectedError(
                            f"Executor {self.executor_id} is not connected",
                            DeliveryState.NOT_SENT,
                            code="executor_disconnected",
                            executor_id=self.executor_id,
                            retry_after=1.0,
                        )
                    runtime = params.get("runtime_metadata")
                    if (
                        method == "tool.execute"
                        and isinstance(runtime, dict)
                        and isinstance(runtime.get("mcp_binding_revision"), dict)
                        and self.capabilities.mcp_credential_bindings is not True
                    ):
                        # Check the physical connection after admission awaits:
                        # a proxy may now route to an unsupported replacement.
                        raise ExecutorDeliveryError(
                            "Executor must be upgraded before using this MCP credential binding.",
                            DeliveryState.NOT_SENT,
                            code="mcp_credential_executor_upgrade_required",
                            executor_id=self.executor_id,
                        )
                    self._queued_send_ids.discard(request_id)
                    send_attempted = True
                    try:
                        await self._send_rpc_message(request)
                    except asyncio.CancelledError:
                        self._connected = False
                        self._fail_submitted_pending(
                            "Executor connection send cancelled", exclude_request_id=request_id
                        )
                        receiver = self._receiver_task
                        if receiver is not None and not receiver.done():
                            receiver.cancel()
                        raise
                    except Exception as exc:
                        # One failed physical write invalidates this transport.
                        # Queued siblings then fail as definitely not sent instead
                        # of charging the same outage to the shared breaker.
                        self._connected = False
                        self._fail_submitted_pending(
                            "Executor connection send failed", exclude_request_id=request_id
                        )
                        receiver = self._receiver_task
                        if receiver is not None and not receiver.done():
                            receiver.cancel()
                        if _write_was_rejected(exc):
                            raise ExecutorDisconnectedError(
                                f"Executor {self.executor_id} rejected the write",
                                DeliveryState.NOT_SENT,
                                code="executor_disconnected",
                                executor_id=self.executor_id,
                                retry_after=1.0,
                            ) from exc
                        raise
                nonlocal submitted
                submitted = True
                return {}

            await self.breaker.call(_do_call, operation=method)
            if on_sent is not None:
                await on_sent()
            result = await asyncio.wait_for(future, timeout=effective_timeout)
            EXECUTOR_WS_RPC_DURATION.labels(method=method).observe(perf_counter() - start)
            return result
        except TimeoutError as exc:
            EXECUTOR_WS_RPC_ERRORS.labels(method=method, error_type="timeout").inc()
            self._pending.pop(request_id, None)
            if replay_safe and stable_call_id and not _retry_attempted:
                return await self._retry_replay_safe_rpc(
                    method=method,
                    params=params,
                    timeout=timeout,
                    on_sent=on_sent,
                    stable_call_id=stable_call_id,
                )
            if send_attempted and method in {
                "tool.execute",
                "llm.complete",
                "skill.assets.prepare",
            }:
                if submitted and method in {"tool.execute", "llm.complete"}:
                    await self._cancel_physical_call(method, params)
                raise ExecutorDeliveryError(
                    f"Executor call {method} timed out after send began",
                    DeliveryState.ACCEPTED_UNKNOWN,
                    executor_id=self.executor_id,
                    retry_after=1.0,
                ) from exc
            raise
        except CircuitBreakerError as exc:
            EXECUTOR_WS_RPC_ERRORS.labels(method=method, error_type="circuit_open").inc()
            self._pending.pop(request_id, None)
            raise ExecutorDeliveryError(
                f"Executor {self.executor_id} transport circuit is open before dispatch",
                DeliveryState.NOT_SENT,
                code="executor_circuit_open",
                executor_id=self.executor_id,
                owner_id=(
                    self.connection_owner.owner_id if self.connection_owner is not None else None
                ),
                epoch=self.epoch,
                retry_after=exc.retry_after_seconds,
                executor_instance_id=self.executor_instance_id,
            ) from exc
        except ExecutorDisconnectedError as exc:
            EXECUTOR_WS_RPC_ERRORS.labels(method=method, error_type="disconnected").inc()
            self._pending.pop(request_id, None)
            if replay_safe and stable_call_id and not _retry_attempted:
                return await self._retry_replay_safe_rpc(
                    method=method,
                    params=params,
                    timeout=timeout,
                    on_sent=on_sent,
                    stable_call_id=stable_call_id,
                )
            if send_attempted and submitted:
                raise ExecutorDisconnectedError(
                    str(exc),
                    DeliveryState.ACCEPTED_UNKNOWN,
                    code="executor_disconnected",
                    executor_id=self.executor_id,
                    retry_after=1.0,
                ) from exc
            raise
        except asyncio.CancelledError:
            self._pending.pop(request_id, None)
            if submitted and method in {"tool.execute", "llm.complete"}:
                from cognis.providers.executor.delivery import preserve_task_execution_on_interrupt

                preserve = method == "tool.execute" and await preserve_task_execution_on_interrupt()
                if not preserve:
                    await self._cancel_physical_call(method, params)
            raise
        except ExecutorRPCError:
            raise
        except _PreSendDispatchError as exc:
            self._pending.pop(request_id, None)
            cause = exc.__cause__
            if isinstance(cause, Exception):
                raise cause from exc
            raise
        except Exception as exc:
            EXECUTOR_WS_RPC_ERRORS.labels(method=method, error_type="unknown").inc()
            self._pending.pop(request_id, None)
            if send_attempted:
                raise ExecutorDeliveryError(
                    f"Executor call {method} failed after send began",
                    DeliveryState.ACCEPTED_UNKNOWN,
                    executor_id=self.executor_id,
                    retry_after=1.0,
                ) from exc
            raise
        finally:
            self._queued_send_ids.discard(request_id)

    async def _retry_replay_safe_rpc(
        self,
        *,
        method: str,
        params: dict[str, Any],
        timeout: float | None,
        on_sent: Callable[[], Awaitable[None]] | None,
        stable_call_id: str,
    ) -> dict[str, Any]:
        """Retry one allowlisted unary call on this or its replacement connection."""

        connection: WebSocketExecutorConnection | None = self if self.connected else None
        if connection is None and self._replay_connection_resolver is not None:
            connection = await self._replay_connection_resolver(
                self.executor_id,
                self,
                min(timeout or _RPC_TIMEOUT_SECONDS, 5.0),
            )
        if connection is None:
            raise ExecutorDeliveryError(
                f"Executor {self.executor_id} did not reconnect for replay-safe retry",
                DeliveryState.TERMINAL,
                code="executor_recovery_timeout",
                executor_id=self.executor_id,
            )
        return await connection.rpc_call(
            method,
            params,
            timeout,
            on_sent=on_sent,
            stable_call_id=stable_call_id,
            replay_safe=True,
            _retry_attempted=True,
        )

    async def _cancel_physical_call(self, method: str, params: dict[str, Any]) -> None:
        """Best-effort cancellation for an already submitted physical call."""
        cancel_method: str | None = None
        cancel_params: dict[str, Any] | None = None
        if method == "tool.execute" and isinstance(params.get("call_id"), str):
            cancel_method = "tool.cancel"
            cancel_params = {"call_id": params["call_id"]}
        elif method == "llm.complete" and isinstance(params.get("request_id"), str):
            cancel_method = "llm.cancel"
            cancel_params = {"request_id": params["request_id"]}
        if cancel_method is None or cancel_params is None or not self._connected:
            return
        with contextlib.suppress(Exception):
            async with asyncio.timeout(_PHYSICAL_CANCEL_SEND_TIMEOUT_SECONDS):
                # The negotiated sender serializes individual wire messages.
                # Cancellation must not queue behind a whole large RPC transfer.
                lock = contextlib.nullcontext() if self._message_sender.enabled else self._send_lock
                async with lock:
                    await self._send_rpc_message(
                        {
                            "jsonrpc": "2.0",
                            "method": cancel_method,
                            "params": cancel_params,
                            "id": uuid.uuid4().hex,
                        }
                    )

    async def isolated_rpc_call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        """Execute a bounded control RPC without affecting the shared circuit breaker."""
        if not self._connected:
            raise ExecutorDisconnectedError(
                f"Executor {self.executor_id} is not connected",
                DeliveryState.NOT_SENT,
                code="executor_disconnected",
                executor_id=self.executor_id,
            )
        await self._ensure_current_ownership()
        request_id = uuid.uuid4().hex
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            async with self._send_lock:
                await self._send_rpc_message(
                    {
                        "jsonrpc": "2.0",
                        "method": method,
                        "params": params,
                        "id": request_id,
                    }
                )
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(request_id, None)

    async def list_tools(
        self,
        *,
        timeout: float | None = None,
        on_sent: Callable[[], Awaitable[None]] | None = None,
        stable_call_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return a physical-connection catalog, never a cached authorization."""
        async with asyncio.timeout(timeout), self._tool_catalog_lock:
            await self._ensure_current_ownership()
            if self._connected and self._tool_catalog is not None:
                return deepcopy(self._tool_catalog)
            epoch = self._tool_catalog_epoch
            result = await self.rpc_call(
                "tool.list",
                {},
                timeout=timeout,
                on_sent=on_sent,
                stable_call_id=stable_call_id,
                replay_safe=True,
            )
            tools = result.get("tools")
            if not isinstance(tools, list):
                return []
            catalog = [cast(dict[str, Any], tool) for tool in tools if isinstance(tool, dict)]
            # Older executors do not advertise invalidations: retain per-call
            # discovery during rolling upgrades, including a failed refresh.
            if (
                result.get("catalog_notifications") is True
                and epoch == self._tool_catalog_epoch
                and self._connected
            ):
                self._tool_catalog = deepcopy(catalog)
            return catalog

    def _invalidate_tool_catalog(self) -> None:
        self._tool_catalog_epoch += 1
        self._tool_catalog = None
        if self._tool_catalog_changed_callback is not None:
            self._tool_catalog_changed_callback(
                self.executor_id, f"{self.epoch}:{self._tool_catalog_epoch}"
            )

    def register_tool_catalog_changed_callback(
        self, callback: Callable[[str, str], None] | None
    ) -> None:
        """Register a synchronous callback for catalog invalidations of this connection."""

        self._tool_catalog_changed_callback = callback

    async def fetch_tool_result(
        self, call_id: str, *, timeout: float = 30.0, scope: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Ask this executor for the outcome of a previously accepted tool call.

        Returns the executor's report with ``state`` in ``active``,
        ``terminal``, or ``unknown``. The caller must compare
        ``executor_instance_id`` with the instance that accepted the call before
        trusting ``unknown`` as evidence that nothing ran.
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
        output_chunk_callback: ToolOutputChunkCallback | None = None,
        *,
        before_send: Callable[[str, str | None], Awaitable[None]] | None = None,
        on_sent: Callable[[str, str | None], Awaitable[None]] | None = None,
    ) -> ToolResult:
        """Execute a tool call on the remote executor."""
        call_id = tool_call.executor_call_id
        tracked = False
        if self._tool_call_started is not None:
            tracked = self._tool_call_started()
            if not tracked:
                return ToolResult(
                    output="Executor tool admission is closed while the controller drains.",
                    is_error=True,
                    metadata={
                        "code": "executor_draining",
                        "delivery_state": DeliveryState.NOT_SENT.value,
                        "retryable": False,
                    },
                )
        if output_chunk_callback is not None:
            self._tool_chunk_callbacks[call_id] = output_chunk_callback
        try:
            result = await self.rpc_call(
                "tool.execute",
                {
                    "call_id": call_id,
                    "tool_name": tool_call.name,
                    "arguments": tool_call.arguments,
                    "runtime_metadata": tool_call.runtime_metadata,
                    "execution_scope_id": tool_call.execution_scope_id,
                    "timeout_seconds": timeout_seconds or 300,
                },
                timeout=float(timeout_seconds + 10) if timeout_seconds else None,
                before_send=before_send,
                on_sent=(
                    (lambda: on_sent(self.executor_id, self.executor_instance_id))
                    if on_sent is not None
                    else None
                ),
            )
            return ToolResult(
                output=str(result.get("output", "")),
                is_error=bool(result.get("is_error", False)),
                duration_ms=result.get("duration_ms"),
                metadata=result.get("metadata")
                if isinstance(result.get("metadata"), dict)
                else None,
                attachments=result.get("attachments"),
                structured_content=result.get("structured_content")
                if isinstance(result.get("structured_content"), dict)
                else None,
            )
        except ExecutorDeliveryError as exc:
            metadata = exc.metadata()
            metadata["code"] = metadata["error_code"]
            metadata["executor_id"] = metadata.get("executor_id") or self.executor_id
            metadata["owner_id"] = metadata.get("owner_id") or (
                self.connection_owner.owner_id if self.connection_owner is not None else None
            )
            metadata["epoch"] = metadata.get("epoch") or self.epoch
            metadata["retryable"] = exc.delivery_state != DeliveryState.TERMINAL
            metadata["transport"] = {
                "route": "physical_websocket",
                "delivery_state": exc.delivery_state.value,
                "close_code": self.close_metadata["close_code"],
                "close_reason": self.close_metadata["close_reason"],
                "error_type": self.close_metadata["error_type"],
                # Authoritative identity of the process that accepted this call.
                # Reconciliation must never infer it from a replacement
                # connection, or a restarted executor could look like the
                # original one and a mutating call could be replayed.
                "executor_instance_id": self.executor_instance_id,
            }
            cause = exc.__cause__
            if isinstance(cause, CircuitBreakerError):
                metadata["circuit"] = cause.metadata()
            output = (
                _transient_executor_output(
                    executor_id=self.executor_id,
                    code="executor_circuit_open",
                )
                if exc.code == "executor_circuit_open"
                else "Executor delivery failed; recovery is restricted to the same executor."
            )
            return ToolResult(
                output=output,
                is_error=True,
                metadata=metadata,
            )
        except TimeoutError:
            return ToolResult(
                output="Tool execution timed out.",
                is_error=True,
                metadata={"code": "tool_execution_timeout", "retryable": False},
            )
        except asyncio.CancelledError:
            raise
        except CircuitBreakerError as exc:
            code = "executor_circuit_open"
            owner = self.connection_owner
            return ToolResult(
                output=_transient_executor_output(executor_id=self.executor_id, code=code),
                is_error=True,
                metadata={
                    "code": code,
                    "delivery_state": DeliveryState.NOT_SENT.value,
                    "executor_id": self.executor_id,
                    "executor_instance_id": self.executor_instance_id,
                    "owner_id": owner.owner_id if owner is not None else None,
                    "epoch": owner.epoch if owner is not None else None,
                    "retryable": True,
                    "same_executor_only": True,
                    "circuit": exc.metadata(),
                },
            )
        except ExecutorRPCError as exc:
            return ToolResult(output=f"Executor RPC error: {exc}", is_error=True)
        except Exception as exc:
            error_detail = str(exc)[:500]
            return ToolResult(output=f"Tool execution failed: {error_detail}", is_error=True)
        finally:
            self._tool_chunk_callbacks.pop(call_id, None)
            if tracked and self._tool_call_finished is not None:
                self._tool_call_finished()

    async def cancel_call(self, call_id: str) -> None:
        """Cancel a running tool execution on the remote executor."""
        try:
            await self.rpc_call("tool.cancel", {"call_id": call_id}, timeout=10.0)
        except Exception:
            _logger.debug(
                "executor_ws: failed to cancel call",
                extra={"extra_data": {"executor_id": self.executor_id, "call_id": call_id}},
            )

    async def request_background(
        self, call_id: str, *, timeout: float = TOOL_BACKGROUND_RPC_TIMEOUT_SECONDS
    ) -> ToolBackgroundRequestOutcome:
        """Ask the executor to move a running tool call into a background job.

        Executors that predate ``tool.background`` ignore unknown methods, so
        callers observe a ``TimeoutError`` rather than an RPC error.
        """

        result = await self.rpc_call("tool.background", {"call_id": call_id}, timeout=timeout)
        return parse_tool_background_rpc_result(result)

    async def cancel_inference(self, request_id: str) -> dict[str, Any] | None:
        try:
            result = await self.rpc_call(
                "llm.cancel",
                {"request_id": request_id},
                timeout=10.0,
            )
            return result if isinstance(result, dict) else None
        except Exception:
            _logger.debug(
                "executor_ws: failed to cancel inference",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        "request_id": request_id,
                    }
                },
            )

        return None

    # ------------------------------------------------------------------
    # LLM inference streaming (via rpc_call, not a protocol method)
    # ------------------------------------------------------------------

    async def llm_complete_stream(
        self,
        request_id: str,
        messages: list[dict[str, Any]],
        model: str,
        *,
        on_sent: Callable[[], Awaitable[None]] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        """Route an LLM completion request to the executor and stream chunks.

        This is NOT on the ``ExecutorConnection`` protocol — it uses
        ``rpc_call("llm.complete", ...)`` and an ``asyncio.Queue`` bridge
        fed by ``llm.chunk`` / ``llm.done`` notifications from the receiver.
        """
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=_INFERENCE_EVENT_QUEUE_MAX_PENDING
        )
        self._inference_queues[request_id] = queue

        try:
            # Send the request — the executor will respond with the initial
            # ack and then stream llm.chunk notifications.
            params: dict[str, Any] = {
                "request_id": request_id,
                "messages": messages,
                "model": model,
                "stream": True,
                **kwargs,
            }
            await self.rpc_call("llm.complete", params, timeout=10.0, on_sent=on_sent)

            # Yield chunks from the queue until llm.done arrives
            chunk_timeout = _inference_chunk_timeout_seconds()
            while True:
                chunk = await asyncio.wait_for(queue.get(), timeout=chunk_timeout)
                if chunk.get("error"):
                    error_chunk = {
                        "error": chunk["error"],
                        "mid_stream_failure": True,
                    }
                    response_error = chunk.get("response_error")
                    if isinstance(response_error, dict):
                        error_chunk["response_error"] = response_error
                    yield error_chunk
                    break
                if chunk.get("done"):
                    yield chunk
                    break
                yield chunk
        except ExecutorDeliveryError as exc:
            yield {
                "error": str(exc),
                "delivery_state": exc.delivery_state,
                "mid_stream_failure": True,
            }
        except TimeoutError:
            yield {
                "error": "LLM inference timed out",
                "mid_stream_failure": True,
            }
        except ExecutorDisconnectedError:
            yield {
                "error": "Executor disconnected during inference",
                "mid_stream_failure": True,
            }
        finally:
            self._inference_queues.pop(request_id, None)
            self._inference_overflowed.discard(request_id)

    def _enqueue_inference_event(
        self, request_id: str, payload: dict[str, Any], *, done: bool = False
    ) -> None:
        queue = self._inference_queues.get(request_id)
        if queue is None:
            return
        if done:
            payload["done"] = True
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            if request_id in self._inference_overflowed:
                return
            self._inference_overflowed.add(request_id)
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
            queue.put_nowait(
                {
                    "error": "Executor inference event queue overflow",
                    "delivery_state": "accepted_unknown",
                    "code": "inference_event_queue_overflow",
                    "mid_stream_failure": True,
                    "done": True,
                }
            )
            self._track_notification_task(
                self.cancel_inference(request_id),
                name=f"executor-inference-overflow-cancel-{request_id}",
            )

    async def llm_transcribe(
        self,
        *,
        request_id: str,
        audio_base64: str,
        audio_encoding: str,
        mime_type: str,
        filename: str,
        model: str,
        provider_preset: str | None = None,
        request_kwargs: dict[str, Any] | None = None,
        prompt: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        return await self.rpc_call(
            "llm.transcribe",
            {
                "request_id": request_id,
                "audio_base64": audio_base64,
                "audio_encoding": audio_encoding,
                "mime_type": mime_type,
                "filename": filename,
                "model": model,
                "provider_preset": provider_preset,
                "prompt": prompt,
                "language": language,
                "request_kwargs": request_kwargs or {},
            },
            timeout=300.0,
        )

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
        """Discover provider models from the executor host perspective."""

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
            timeout=30.0,
        )
        models = result.get("models", [])
        return (
            [dict(item) for item in models if isinstance(item, dict)]
            if isinstance(models, list)
            else []
        )

    async def local_model_status(self) -> OllamaRuntimeStatus:
        """Inspect the pinned executor-local Ollama runtime."""

        result = await self.rpc_call(
            "local_model.status",
            {},
            timeout=30.0,
            replay_safe=True,
        )
        return OllamaRuntimeStatus.model_validate(result)

    async def local_model_show(self, runtime_name: str) -> dict[str, Any]:
        """Fetch read-only metadata for one canonical model."""

        return await self.rpc_call(
            "local_model.show",
            {"runtime_name": runtime_name},
            timeout=30.0,
            replay_safe=True,
        )

    async def local_model_operation_start(
        self,
        request: OllamaRuntimeStartRequest,
    ) -> OllamaRuntimeOperationStatus:
        """Start or resume one idempotent managed Ollama operation."""

        result = await self.rpc_call(
            "local_model.operation.start",
            request.model_dump(mode="json"),
            timeout=30.0,
        )
        return OllamaRuntimeOperationStatus.model_validate(result)

    async def local_model_operation_status(
        self,
        operation_id: str,
    ) -> OllamaRuntimeOperationStatus:
        result = await self.rpc_call(
            "local_model.operation.status",
            {"operation_id": operation_id},
            timeout=15.0,
        )
        return OllamaRuntimeOperationStatus.model_validate(result)

    async def local_model_operation_cancel(self, operation_id: str) -> dict[str, Any]:
        return await self.rpc_call(
            "local_model.operation.cancel",
            {"operation_id": operation_id},
            timeout=30.0,
        )

    async def lsp_status(self) -> dict[str, Any]:
        """Fetch normalized LSP status from a remote executor."""
        return await self.rpc_call(
            "lsp.status",
            {},
            timeout=_LSP_STATUS_TIMEOUT_SECONDS,
            replay_safe=True,
        )

    async def background_shell_status(self, *, include_completed: bool = False) -> dict[str, Any]:
        """Share concurrent status reads on this connection without caching results."""
        if not self._connected:
            raise ExecutorDisconnectedError(
                f"Executor {self.executor_id} is not connected",
                DeliveryState.NOT_SENT,
                code="executor_disconnected",
                executor_id=self.executor_id,
                retry_after=1.0,
            )
        await self._ensure_current_ownership()
        return await self._shell_status_reads.read(include_completed=include_completed)

    async def _fetch_background_shell_status(self, include_completed: bool) -> dict[str, Any]:
        from cognis.providers.executor.shell_status import bind_shell_status

        result = await self.rpc_call(
            "shell.background_status",
            {"include_completed": include_completed},
            timeout=10.0,
        )
        return bind_shell_status(result, self.executor_id)

    async def background_shell_stop(
        self, *, shell_id: str, conversation_id: str, incarnation: str
    ) -> dict[str, Any]:
        """Stop one background shell on its owner's request.

        Not replay-safe: a lost response is reported to the caller, which
        reconciles through a fresh status read instead of resending.
        """
        if not self._connected:
            raise ExecutorDisconnectedError(
                f"Executor {self.executor_id} is not connected",
                DeliveryState.NOT_SENT,
                code="executor_disconnected",
                executor_id=self.executor_id,
                retry_after=1.0,
            )
        await self._ensure_current_ownership()
        return await self.rpc_call(
            "shell.background_stop",
            {"shell_id": shell_id, "conversation_id": conversation_id, "incarnation": incarnation},
            timeout=15.0,
        )

    async def file_digests(self, *, paths: list[str]) -> dict[str, Any]:
        """Read-only SHA-256 of regular files on this executor, without caching."""
        if not self._connected:
            raise ExecutorDisconnectedError(
                f"Executor {self.executor_id} is not connected",
                DeliveryState.NOT_SENT,
                code="executor_disconnected",
                executor_id=self.executor_id,
                retry_after=1.0,
            )
        await self._ensure_current_ownership()
        return await self.rpc_call("fs.digest", {"paths": list(paths)}, timeout=10.0)

    async def oauth_loopback_start(
        self,
        *,
        state: str,
        ttl_seconds: int,
        callback_path: str = "/oauth/callback",
    ) -> dict[str, Any]:
        """Start a temporary executor-local OAuth loopback callback listener."""

        return await self.rpc_call(
            "oauth.loopback_start",
            {
                "state": state,
                "ttl_seconds": ttl_seconds,
                "callback_path": callback_path,
            },
            timeout=10.0,
        )

    async def oauth_loopback_stop(self, *, listener_id: str) -> dict[str, Any]:
        """Stop a temporary executor-local OAuth loopback callback listener."""

        return await self.rpc_call(
            "oauth.loopback_stop",
            {"listener_id": listener_id},
            timeout=10.0,
        )

    # ------------------------------------------------------------------
    # Background receiver
    # ------------------------------------------------------------------

    async def _receive_loop(self) -> None:
        """Read messages from the WebSocket and dispatch them."""
        try:
            while self._connected:
                if not await self._receive_frame():
                    break
        finally:
            self._connected = False
            await self._message_receiver.close()
            await self._terminate_pending("Executor disconnected")

    async def _receive_frame(self) -> bool:
        """Scope payloads and dispatch closures to one frame, never an idle wait.

        A handled frame returns before another receive. The inner loop preserves
        the ownership-loss/disconnect break boundary. Pending futures and dispatch
        tasks retain their own payloads for as long as their consumers need them.
        """
        try:
            while self._connected:
                try:
                    async with asyncio.timeout(self._message_receiver.receive_timeout):
                        data = await self._ws.receive_json()
                except WebSocketDisconnect as exc:
                    self._close_code = exc.code
                    self._close_reason = str(exc.reason)[:200] if exc.reason else None
                    self._close_error_type = type(exc).__name__
                    break

                if data is None:
                    break
                if not isinstance(data, dict):
                    raise TypeError("Executor WebSocket frame must be a JSON object")

                # Every physical-socket frame is fenced at receipt time.  A
                # takeover may happen after a request was sent but before its
                # response arrives, so outbound validation alone is not enough.
                await self._ensure_current_ownership()
                data = await self._message_receiver.feed(data)
                if data is None:
                    continue
                # A valid frame on this owned physical socket proves that the
                # transport recovered. Do not leave outbound dispatch blocked by
                # stale breaker state while the same duplex connection is active.
                if not await self._apply_owned_effect(
                    lambda: self.breaker.reset_nowait(
                        reason="owned_inbound_frame",
                        operation="receive",
                    )
                ):
                    await self._close_for_ownership_loss()
                    break

                # JSON-RPC response (has "id" and "result" or "error")
                msg_id = data.get("id")
                if isinstance(msg_id, str) and msg_id in self._pending:
                    response_id = msg_id

                    def resolve_response(
                        response_id: str = response_id,
                        response: dict[str, Any] = data,
                    ) -> None:
                        # The ownership fence can yield while timeout/cancellation
                        # removes this waiter. A late response must not close the socket.
                        future = self._pending.pop(response_id, None)
                        if future is not None and not future.done():
                            if "error" in response:
                                err = response["error"]
                                future.set_exception(
                                    ExecutorRPCError(
                                        err.get("code", -1),
                                        err.get("message", "Unknown error"),
                                        err.get("data"),
                                    )
                                )
                            else:
                                future.set_result(response.get("result", {}))

                    if not await self._apply_owned_effect(resolve_response):
                        await self._close_for_ownership_loss()
                        break
                    return True

                # JSON-RPC notification (has "method" but no "id", or id is
                # not in pending — treat as notification)
                method = data.get("method")
                if method == "executor.tools_changed":
                    self._invalidate_tool_catalog()
                elif method == "executor.heartbeat":
                    self.last_heartbeat = datetime.now(UTC)
                    if self._heartbeat_callback is not None:
                        progress_task = self._track_notification_task(
                            self._renew_ownership_from_heartbeat(self.last_heartbeat),
                            name=f"executor-heartbeat-renewal-{self.executor_id}",
                        )
                    params = data.get("params", {})
                    call_snapshot = (
                        params.get("call_snapshot") if isinstance(params, dict) else None
                    )
                    normalized_call_snapshot = normalize_executor_call_snapshot(call_snapshot)
                    if (
                        normalized_call_snapshot is not None
                        and self._call_snapshot_callback is not None
                        and normalized_call_snapshot.executor_instance_id
                        == self.executor_instance_id
                    ):
                        self._track_notification_task(
                            self._dispatch_callback(
                                self._call_snapshot_callback,
                                self.executor_id,
                                normalized_call_snapshot.model_dump(mode="json"),
                                include_owner=True,
                                fence_callback=False,
                            ),
                            name=f"executor-call-snapshot-{self.executor_id}",
                        )
                    snapshot = params.get("resource_snapshot") if isinstance(params, dict) else None
                    if (
                        isinstance(snapshot, dict)
                        and self._resource_snapshot_callback is not None
                        and _resource_snapshot_payload_is_bounded(snapshot)
                    ):
                        normalized_snapshot = normalize_executor_resource_snapshot(snapshot)
                        if normalized_snapshot is not None:
                            self._queue_resource_snapshot(
                                normalized_snapshot.model_dump(
                                    mode="json",
                                    exclude={"freshness"},
                                )
                            )
                elif method == "tool.progress":
                    params = data.get("params", {})
                    call_id = str(params.get("call_id") or "")
                    chunk = params.get("delta")
                    if chunk is None:
                        chunk = params.get("content")
                    if chunk is None:
                        chunk = params.get("text")
                    callback = self._tool_chunk_callbacks.get(call_id)
                    if callback is not None and chunk is not None:
                        tasks = self._tool_progress_tasks.setdefault(call_id, set())
                        if len(tasks) >= _TOOL_PROGRESS_MAX_PENDING_PER_CALL:
                            if call_id not in self._tool_progress_overflowed:
                                self._tool_progress_overflowed.add(call_id)
                                self._track_notification_task(
                                    self.cancel_call(call_id),
                                    name=f"executor-tool-progress-overflow-{call_id}",
                                )
                            return True
                        stream = params.get("stream")
                        progress_task = self._track_notification_task(
                            self._dispatch_callback(
                                callback,
                                str(chunk),
                                str(stream) if stream is not None else None,
                                include_owner=False,
                                fence_callback=True,
                            ),
                            name=f"executor-tool-progress-{self.executor_id}-{call_id}",
                        )
                        tasks.add(progress_task)
                        progress_task.add_done_callback(tasks.discard)
                    _logger.debug(
                        "executor_ws: tool progress",
                        extra={
                            "extra_data": {
                                "executor_id": self.executor_id,
                                "call_id": call_id,
                            }
                        },
                    )
                elif method == "program.tool_call":
                    params = data.get("params", {})
                    if msg_id is None or not isinstance(params, dict):
                        continue
                    self._track_notification_task(
                        self._answer_program_tool_call(str(msg_id), params),
                        name=f"executor-program-tool-call-{self.executor_id}",
                    )
                elif method == "program.tool_cancel":
                    params = data.get("params", {})
                    cancel_request_id = (
                        params.get("request_id") if isinstance(params, dict) else None
                    )
                    task = self._program_tool_call_tasks.get(str(cancel_request_id))
                    if task is not None and task is not asyncio.current_task():
                        task.cancel()
                elif method == "llm.chunk":
                    params = data.get("params", {})
                    if not isinstance(params, dict):
                        params = {}
                    req_id = params.get("request_id")
                    if isinstance(req_id, str) and req_id in self._inference_queues:
                        inference_request_id = req_id

                        def enqueue_chunk(
                            request_id: str = inference_request_id,
                            payload: dict[str, Any] = params,
                        ) -> None:
                            self._enqueue_inference_event(request_id, payload)

                        if not await self._apply_owned_effect(enqueue_chunk):
                            await self._close_for_ownership_loss()
                            break
                elif method == "llm.done":
                    params = data.get("params", {})
                    if not isinstance(params, dict):
                        params = {}
                    req_id = params.get("request_id")
                    if isinstance(req_id, str) and req_id in self._inference_queues:
                        inference_request_id = req_id
                        params["done"] = True

                        def enqueue_done(
                            request_id: str = inference_request_id,
                            payload: dict[str, Any] = params,
                        ) -> None:
                            self._enqueue_inference_event(request_id, payload, done=True)

                        if not await self._apply_owned_effect(enqueue_done):
                            await self._close_for_ownership_loss()
                            break
                elif method == "shell.background_completed":
                    params = data.get("params", {})
                    if self._background_shell_completed_callback is not None:
                        self._track_notification_task(
                            self._dispatch_callback(
                                self._background_shell_completed_callback,
                                self.executor_id,
                                params if isinstance(params, dict) else {},
                                include_owner=True,
                                fence_callback=True,
                            ),
                            name=f"executor-shell-completed-{self.executor_id}",
                        )
                elif method == "channel.message":
                    params = data.get("params", {})
                    acct_id = params.get("account_id")
                    cb = self._channel_message_callbacks.get(acct_id) if acct_id else None
                    if cb is not None:
                        self._track_notification_task(
                            self._dispatch_callback(
                                cb,
                                params.get("message", {}),
                                include_owner=True,
                                fence_callback=False,
                            ),
                            name=f"executor-channel-message-{self.executor_id}",
                        )
                elif method == "channel.status":
                    params = data.get("params", {})
                    acct_id = params.get("account_id")
                    cb = self._channel_status_callbacks.get(acct_id) if acct_id else None
                    if cb is not None:
                        self._track_notification_task(
                            self._dispatch_callback(
                                cb,
                                params.get("status", {}),
                                include_owner=True,
                                fence_callback=True,
                            ),
                            name=f"executor-channel-status-{self.executor_id}",
                        )
                elif method == "oauth.loopback_callback":
                    params = data.get("params", {})
                    if self._oauth_loopback_callback is not None:
                        self._track_notification_task(
                            self._dispatch_callback(
                                self._oauth_loopback_callback,
                                self.executor_id,
                                params if isinstance(params, dict) else {},
                                include_owner=True,
                                fence_callback=False,
                            ),
                            name=f"executor-oauth-callback-{self.executor_id}",
                        )
                elif method == "local_model.progress":
                    params = data.get("params", {})
                    if isinstance(params, dict):
                        progress = _normalize_local_model_progress(params)
                        if progress is not None:
                            self._queue_local_model_progress(progress)
                elif method == "local_model.completed":
                    params = data.get("params", {})
                    if (
                        isinstance(params, dict)
                        and self._local_model_completed_callback is not None
                    ):
                        completion = _normalize_local_model_completion(params)
                        if completion is None:
                            return True
                        operation_id = str(completion["operation_id"])
                        if operation_id:
                            self._pending_local_model_progress.pop(operation_id, None)
                        self._track_notification_task(
                            self._dispatch_callback(
                                self._local_model_completed_callback,
                                self.executor_id,
                                completion,
                                include_owner=True,
                                fence_callback=False,
                            ),
                            name=(
                                f"executor-local-model-completed-{self.executor_id}-{operation_id}"
                            ),
                        )
                else:
                    _logger.debug(
                        "executor_ws: unknown notification",
                        extra={
                            "extra_data": {
                                "executor_id": self.executor_id,
                                "method": method,
                            }
                        },
                    )
                return True
        except asyncio.CancelledError:
            return False
        except Exception as exc:
            self._close_error_type = type(exc).__name__
            _logger.warning(
                "executor_ws: receiver loop error",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        **self.close_metadata,
                    }
                },
                exc_info=True,
            )
        return False

    # ------------------------------------------------------------------
    # Channel adapter callback registration
    # ------------------------------------------------------------------

    def register_channel_callback(
        self,
        account_id: str,
        on_message: Any,
        on_status: Any | None = None,
    ) -> None:
        """Register callbacks for channel.message and channel.status notifications."""
        self._channel_message_callbacks[account_id] = on_message
        if on_status is not None:
            self._channel_status_callbacks[account_id] = on_status

    def unregister_channel_callback(self, account_id: str) -> None:
        """Remove channel notification callbacks for an account."""
        self._channel_message_callbacks.pop(account_id, None)
        self._channel_status_callbacks.pop(account_id, None)

    def register_background_shell_completed_callback(self, callback: Any | None) -> None:
        """Register a callback for background shell completion notifications."""

        self._background_shell_completed_callback = callback

    def register_oauth_loopback_callback(self, callback: Any | None) -> None:
        """Register a callback for executor-local OAuth callback notifications."""

        self._oauth_loopback_callback = callback

    def register_resource_snapshot_callback(self, callback: Any | None) -> None:
        """Register a callback for cadence-limited current resource snapshots."""

        self._resource_snapshot_callback = callback

    def register_call_snapshot_callback(self, callback: Any | None) -> None:
        """Register a callback for every valid call-liveness snapshot."""

        self._call_snapshot_callback = callback

    def register_heartbeat_callback(self, callback: Any | None) -> None:
        """Register the DB ownership renewal callback for executor heartbeats."""

        self._heartbeat_callback = callback
        if callback is not None and self._receiver_task is not None:
            self._start_ownership_watchdog()

    def register_ownership_check_callback(self, callback: Any | None) -> None:
        """Register the authoritative pre-dispatch ownership check."""

        self._ownership_check_callback = callback

    def register_owned_callback_dispatcher(self, callback: Any | None) -> None:
        """Register durable callback dispatch serialized by owner/epoch."""

        self._owned_callback_dispatcher = callback

    def register_owned_effect_dispatcher(self, callback: Any | None) -> None:
        """Register atomic in-memory dispatch under the durable owner fence."""

        self._owned_effect_dispatcher = callback

    def _queue_resource_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Keep only the newest pending snapshot and one bounded dispatch task."""

        self._pending_resource_snapshot = snapshot
        if self._resource_snapshot_task is None or self._resource_snapshot_task.done():
            self._resource_snapshot_task = asyncio.create_task(
                self._drain_resource_snapshots(),
                name=f"executor-resource-snapshot-{self.executor_id}",
            )

    async def _drain_resource_snapshots(self) -> None:
        while self._connected and self._pending_resource_snapshot is not None:
            loop = asyncio.get_running_loop()
            if self._resource_snapshot_last_dispatched_at is not None:
                remaining = _RESOURCE_SNAPSHOT_DISPATCH_INTERVAL_SECONDS - (
                    loop.time() - self._resource_snapshot_last_dispatched_at
                )
                if remaining > 0:
                    await asyncio.sleep(remaining)
            snapshot = self._pending_resource_snapshot
            self._pending_resource_snapshot = None
            callback = self._resource_snapshot_callback
            if callback is None:
                return
            try:
                await self._dispatch_callback(
                    callback,
                    self.executor_id,
                    snapshot,
                    include_owner=True,
                    fence_callback=False,
                )
            except Exception:
                _logger.debug(
                    "executor_ws: resource snapshot callback failed",
                    extra={"extra_data": {"executor_id": self.executor_id}},
                    exc_info=True,
                )
            finally:
                self._resource_snapshot_last_dispatched_at = loop.time()

    def register_local_model_callbacks(
        self,
        *,
        on_progress: Any | None,
        on_completed: Any | None,
    ) -> None:
        """Register controller callbacks for managed Ollama notifications."""

        self._local_model_progress_callback = on_progress
        self._local_model_completed_callback = on_completed

    def _queue_local_model_progress(self, payload: dict[str, Any]) -> None:
        operation_id = str(payload.get("operation_id") or "")
        if not operation_id:
            return
        pending = self._pending_local_model_progress
        if operation_id not in pending and len(pending) >= _LOCAL_MODEL_NOTIFICATION_MAX_PENDING:
            pending.pop(next(iter(pending)))
        pending[operation_id] = payload
        if (
            self._local_model_notification_task is None
            or self._local_model_notification_task.done()
        ):
            self._local_model_notification_task = asyncio.create_task(
                self._drain_local_model_notifications(),
                name=f"executor-local-model-notifications-{self.executor_id}",
            )

    async def _drain_local_model_notifications(self) -> None:
        while self._connected and self._pending_local_model_progress:
            if self._pending_local_model_progress:
                operation_id = next(iter(self._pending_local_model_progress))
                payload = self._pending_local_model_progress.pop(operation_id)
            else:
                return
            callback = self._local_model_progress_callback
            if callback is None:
                continue
            try:
                await self._dispatch_callback(
                    callback,
                    self.executor_id,
                    payload,
                    include_owner=True,
                    fence_callback=False,
                )
            except Exception:
                _logger.debug(
                    "executor_ws: local model callback failed",
                    extra={
                        "extra_data": {
                            "executor_id": self.executor_id,
                            "operation_id": operation_id,
                            "kind": "progress",
                        }
                    },
                    exc_info=True,
                )

    def _fail_pending(self, reason: str) -> None:
        """Fail all pending RPC futures with a disconnection error."""
        queued = {
            request_id: future
            for request_id, future in self._pending.items()
            if request_id in self._queued_send_ids
        }
        for request_id, future in self._pending.items():
            if request_id in queued:
                continue
            if not future.done():
                future.set_exception(ExecutorDisconnectedError(reason))
        self._pending = queued

    def _fail_submitted_pending(self, reason: str, *, exclude_request_id: str) -> None:
        """Fail submitted calls while leaving lock-queued calls definitely unsent."""

        for request_id, future in self._pending.items():
            if request_id == exclude_request_id or request_id in self._queued_send_ids:
                continue
            if not future.done():
                future.set_exception(ExecutorDisconnectedError(reason))

    async def _terminate_pending(self, reason: str) -> None:
        """Promptly terminate all RPC, stream, and queued notification work."""

        self._pending_resource_snapshot = None
        current_task = asyncio.current_task()
        for task in (self._resource_snapshot_task, self._local_model_notification_task):
            if task is not None and task is not current_task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        watchdog = self._ownership_watchdog_task
        if (
            not self._ownership_closing
            and watchdog is not None
            and watchdog is not current_task
            and not watchdog.done()
        ):
            watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog
        self._pending_local_model_progress.clear()
        notification_tasks = [
            task
            for task in self._notification_tasks
            if task is not current_task
            and task is not self._ownership_closing_task
            and not task.done()
        ]
        for task in notification_tasks:
            task.cancel()
        if notification_tasks:
            await asyncio.gather(*notification_tasks, return_exceptions=True)
        self._notification_tasks.clear()
        self._tool_progress_tasks.clear()
        self._tool_progress_overflowed.clear()
        self._fail_pending(reason)
        for queue in self._inference_queues.values():
            while True:
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                    continue
                break
            queue.put_nowait({"error": reason, "done": True})
        self._inference_queues.clear()
        self._inference_overflowed.clear()

    async def _ensure_current_ownership(self) -> None:
        if self._ownership_check_callback is None:
            return
        if await self._ownership_check_callback() is True:
            return
        await self._close_for_ownership_loss()
        raise ExecutorDisconnectedError(
            "Executor connection ownership lost",
            DeliveryState.NOT_SENT,
            code="executor_disconnected",
            executor_id=self.executor_id,
        )

    def _start_ownership_watchdog(self) -> None:
        if self._heartbeat_callback is None or self._ownership_watchdog_task is not None:
            return
        self._ownership_deadline = (
            asyncio.get_running_loop().time() + EXECUTOR_CONNECTION_LEASE_TTL_SECONDS
        )
        self._ownership_watchdog_task = asyncio.create_task(
            self._ownership_watchdog_loop(),
            name=f"executor-ownership-watchdog-{self.executor_id}",
        )

    async def _ownership_watchdog_loop(self) -> None:
        while self._connected:
            deadline = self._ownership_deadline
            if deadline is None:
                return
            delay = deadline - asyncio.get_running_loop().time()
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            await self._close_for_ownership_loss()
            return

    async def _close_for_ownership_loss(self) -> None:
        self._ownership_closing = True
        self._ownership_closing_task = asyncio.current_task()
        self._close_code = 4409
        self._close_reason = "Executor connection ownership lost"
        self._close_error_type = "ExecutorOwnershipLost"
        self._connected = False
        with contextlib.suppress(Exception):
            await self._ws.close(code=4409, reason=self._close_reason)
        receiver = self._receiver_task
        if receiver is not None and receiver is not asyncio.current_task() and not receiver.done():
            receiver.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await receiver
        watchdog = self._ownership_watchdog_task
        if watchdog is not None and watchdog is not asyncio.current_task() and not watchdog.done():
            watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog
        await self._terminate_pending(self._close_reason)

    def _track_notification_task(self, awaitable: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(awaitable, name=name)
        self._notification_tasks.add(task)
        task.add_done_callback(self._notification_tasks.discard)
        return task

    async def wait_tool_progress(self, call_id: str) -> bool:
        tasks = tuple(self._tool_progress_tasks.pop(call_id, set()))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        overflowed = call_id in self._tool_progress_overflowed
        self._tool_progress_overflowed.discard(call_id)
        return not overflowed

    async def _dispatch_callback(
        self,
        callback: Any,
        *args: Any,
        include_owner: bool,
        fence_callback: bool,
    ) -> None:
        try:
            if self.connection_owner is not None:
                callback_args = (self.connection_owner, *args) if include_owner else args
                if self._owned_callback_dispatcher is None or not fence_callback:
                    result = callback(*callback_args)
                else:
                    result = self._owned_callback_dispatcher(
                        self.connection_owner,
                        callback,
                        *callback_args,
                    )
            else:
                result = callback(*args)
            if inspect.isawaitable(result):
                if include_owner and not fence_callback and self.connection_owner is not None:
                    await self._await_callback_while_owned(result)
                else:
                    await result
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.debug(
                "executor_ws: executor callback failed",
                extra={"extra_data": {"executor_id": self.executor_id}},
                exc_info=True,
            )

    async def _await_callback_while_owned(self, awaitable: Any) -> None:
        """Cancel connection-owned work promptly when its owner epoch changes."""

        task = asyncio.ensure_future(awaitable)
        try:
            while not task.done():
                done, _pending = await asyncio.wait(
                    {task},
                    timeout=_OWNED_CALLBACK_POLL_SECONDS,
                )
                if done:
                    break
                if (
                    self._ownership_check_callback is not None
                    and await self._ownership_check_callback() is not True
                ):
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    return
            await task
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _renew_ownership_from_heartbeat(self, received_at: datetime) -> None:
        if self._heartbeat_callback is None:
            return
        current = await self._heartbeat_callback(received_at)
        if current is not True:
            await self._close_for_ownership_loss()
            return
        self._ownership_deadline = (
            asyncio.get_running_loop().time() + EXECUTOR_CONNECTION_LEASE_TTL_SECONDS
        )

    async def _apply_owned_effect(self, effect: Callable[[], None]) -> bool:
        if self.connection_owner is None:
            effect()
            return True
        if self._owned_effect_dispatcher is not None:
            return bool(await self._owned_effect_dispatcher(self.connection_owner, effect))
        if (
            self._ownership_check_callback is not None
            and await self._ownership_check_callback() is not True
        ):
            return False
        effect()
        return True


# ---------------------------------------------------------------------------
# WebSocketExecutorProvider
# ---------------------------------------------------------------------------


class WebSocketExecutorProvider:
    """Manages remote executor connections via WebSocket.

    Executors are pre-registered in the database.  When an executor process
    starts, it connects to ``WS /api/executor/ws`` and sends
    ``executor.ready``.  The provider matches the connection to a pending
    registration and makes it available for tool execution.
    """

    def __init__(self, *, browser_terminal_state_path: Path | None = None) -> None:
        self._connections: dict[str, WebSocketExecutorConnection] = {}
        self._handles: dict[str, ExecutorHandle] = {}
        self._ready_events: dict[str, asyncio.Event] = {}
        self._connection_waiters: dict[str, set[asyncio.Event]] = {}
        self._background_shell_completed_callback: Any | None = None
        self._tool_catalog_changed_callback: Callable[[str, str], None] | None = None
        self._oauth_loopback_callback: Any | None = None
        self._local_model_progress_callback: Any | None = None
        self._local_model_completed_callback: Any | None = None
        self._browser_terminal_state_path = browser_terminal_state_path
        self._pending_browser_terminal = self._load_browser_terminal_pending()
        self._browser_terminal_flush_tasks: dict[str, asyncio.Task[None]] = {}
        self._browser_terminal_flush_locks: dict[str, asyncio.Lock] = {}
        self._browser_terminal_shutdown = False
        self._cluster_enabled = False
        self._cluster_session_factory: Any | None = None
        self._cluster_directory: Any | None = None
        self._cluster_runtime: Any | None = None
        self._cluster_auth: Any | None = None
        self._forwarded_connections: dict[tuple[str, str, int], ForwardedExecutorConnection] = {}
        self._forwarded_by_executor: dict[str, ForwardedExecutorConnection] = {}
        # Proxies removed from routing that are still draining in-flight calls.
        # Tracked so shutdown can close them instead of orphaning drain tasks.
        self._retiring_forwarded: set[ForwardedExecutorConnection] = set()
        self._cluster_refresh_task: asyncio.Task[None] | None = None
        self._cluster_refresh_lock = asyncio.Lock()
        self._cluster_lease_store: DatabaseLeaseStore | None = None
        self._missing_self_owned_connections: dict[str, float] = {}
        self._tool_admission_open = True
        self._active_tool_tasks: set[asyncio.Task[Any]] = set()
        self._detached_tool_tasks: set[asyncio.Task[Any]] = set()
        self._tool_calls_settled = asyncio.Event()
        self._tool_calls_settled.set()

    def _tool_call_started(self) -> bool:
        """Atomically admit and track one physical tool operation."""

        if not self._tool_admission_open:
            return False
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Tool execution requires an asyncio task")
        self._active_tool_tasks.add(task)
        self._tool_calls_settled.clear()
        return True

    def _tool_call_finished(self) -> None:
        """Remove the current physical tool operation from drain tracking."""

        task = asyncio.current_task()
        if task is not None:
            self._active_tool_tasks.discard(task)
        self._set_tool_calls_settled_if_idle()

    def track_detached_tool_call(self, task: asyncio.Task[Any]) -> None:
        """Track an accepted bridge tool after its requester transport disconnects."""

        if task.done() or task in self._detached_tool_tasks:
            return
        self._detached_tool_tasks.add(task)
        self._tool_calls_settled.clear()

        def settled(done: asyncio.Task[Any]) -> None:
            self._detached_tool_tasks.discard(done)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                done.exception()
            self._set_tool_calls_settled_if_idle()

        task.add_done_callback(settled)

    def _set_tool_calls_settled_if_idle(self) -> None:
        if not self._active_tool_tasks and not self._detached_tool_tasks:
            self._tool_calls_settled.set()

    async def drain_tool_calls(self, *, timeout_seconds: float) -> bool:
        """Close physical tool admission and wait for accepted tools to settle.

        Result, status, reconciliation, and explicit cancellation RPCs remain
        available. A timeout or cancellation stops only this wait. It never
        cancels an accepted tool operation.
        """

        self._tool_admission_open = False
        self._set_tool_calls_settled_if_idle()
        if self._tool_calls_settled.is_set():
            return True
        if timeout_seconds <= 0:
            return False
        try:
            async with asyncio.timeout(timeout_seconds):
                await self._tool_calls_settled.wait()
        except TimeoutError:
            return False
        return True

    async def configure_cluster(
        self,
        *,
        enabled: bool,
        session_factory: Any,
        controller_directory: Any,
        controller_runtime: Any,
        auth_provider: Any,
    ) -> None:
        """Enable DB-backed remote-owner discovery only in HA mode."""

        self._cluster_enabled = enabled
        if not enabled:
            return
        self._cluster_session_factory = session_factory
        self._cluster_lease_store = DatabaseLeaseStore(session_factory)
        self._cluster_directory = controller_directory
        self._cluster_runtime = controller_runtime
        self._cluster_auth = auth_provider
        await self.refresh_cluster_directory()
        self._cluster_refresh_task = asyncio.create_task(
            self._cluster_refresh_loop(),
            name="executor-cluster-directory-refresh",
        )

    async def _cluster_refresh_loop(self) -> None:
        while self._cluster_enabled:
            try:
                await asyncio.sleep(1.0)
                await self.refresh_cluster_directory()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.warning("executor cluster directory refresh failed", exc_info=True)

    async def refresh_cluster_directory(self) -> None:
        async with self._cluster_refresh_lock:
            await self._refresh_cluster_directory_once()

    async def _refresh_cluster_directory_once(self) -> None:
        if not self._cluster_enabled or self._cluster_session_factory is None:
            return
        if (
            self._cluster_directory is None
            or self._cluster_runtime is None
            or self._cluster_auth is None
        ):
            return
        discovered: dict[str, ForwardedExecutorConnection] = {}
        discovered_handles: dict[str, ExecutorHandle] = {}
        observed_self_owned: set[str] = set()
        candidate_cache = {
            key: proxy
            for key, proxy in self._forwarded_connections.items()
            if not proxy.closing and not proxy.retiring
        }
        async with self._cluster_session_factory() as session:
            now = database_now_expression(session)
            leases = list(
                (
                    await session.scalars(
                        select(CoordinationLeaseRow).where(
                            CoordinationLeaseRow.resource_key.like("executor_connection:%"),
                            CoordinationLeaseRow.lease_expires_at > now,
                        )
                    )
                ).all()
            )
            remote_leases = [
                lease
                for lease in leases
                if lease.owner_id != self._cluster_runtime.owner_id
                and self.get_local_connection(
                    lease.resource_key.removeprefix("executor_connection:")
                )
                is None
            ]
            controllers = (
                await self._cluster_directory.get_ready_many(
                    {lease.owner_id for lease in remote_leases}
                )
                if remote_leases
                else {}
            )
            executor_ids = {
                lease.resource_key.removeprefix("executor_connection:")
                for lease in remote_leases
                if lease.owner_id in controllers and controllers[lease.owner_id].internal_url
            }
            executor_rows = (
                {
                    row.executor_id: row
                    for row in await session.scalars(
                        select(ExecutorRow)
                        .where(ExecutorRow.executor_id.in_(executor_ids))
                        .options(executor_observed_tools_deferred())
                    )
                }
                if executor_ids
                else {}
            )
            for lease in leases:
                executor_id = lease.resource_key.removeprefix("executor_connection:")
                if self.get_local_connection(executor_id) is not None:
                    self._missing_self_owned_connections.pop(executor_id, None)
                    continue
                if self._cluster_runtime is None:
                    continue
                if lease.owner_id == self._cluster_runtime.owner_id:
                    observed_self_owned.add(executor_id)
                    observed_at = perf_counter()
                    first_missing = self._missing_self_owned_connections.setdefault(
                        executor_id, observed_at
                    )
                    if (
                        observed_at - first_missing >= SELF_OWNED_MISSING_CONNECTION_GRACE_SECONDS
                        and self._cluster_lease_store is not None
                    ):
                        released = await self._cluster_lease_store.release(
                            Lease(
                                resource_key=lease.resource_key,
                                owner_id=lease.owner_id,
                                fencing_token=int(lease.fencing_token),
                                lease_expires_at=lease.lease_expires_at,
                            )
                        )
                        if released:
                            _logger.warning(
                                "executor cluster directory released stale self-owned lease",
                                extra={
                                    "extra_data": {
                                        "executor_id": executor_id,
                                        "owner_id": lease.owner_id,
                                        "connection_epoch": int(lease.fencing_token),
                                    }
                                },
                            )
                            self._missing_self_owned_connections.pop(executor_id, None)
                    continue
                self._missing_self_owned_connections.pop(executor_id, None)
                controller = controllers.get(lease.owner_id)
                if controller is None or not controller.internal_url:
                    continue
                row = executor_rows.get(executor_id)
                if row is None or row.status != "active":
                    continue
                capabilities = ExecutorCapabilities.model_validate(
                    (row.runtime_metadata or {}).get("capabilities") or {}
                )
                runtime_metadata = dict(row.runtime_metadata or {})
                key = (executor_id, lease.owner_id, int(lease.fencing_token))
                proxy = candidate_cache.get(key)
                if proxy is None or proxy.closing or proxy.retiring:
                    proxy = ForwardedExecutorConnection(
                        executor_id=executor_id,
                        capabilities=capabilities,
                        owner_id=lease.owner_id,
                        epoch=int(lease.fencing_token),
                        owner_internal_url=controller.internal_url,
                        requester_owner_id=self._cluster_runtime.owner_id,
                        auth_provider=self._cluster_auth,
                    )
                    candidate_cache[key] = proxy
                else:
                    # Keep a stable proxy transport, but refresh its advertised
                    # capabilities and endpoint metadata on every directory poll.
                    proxy.capabilities = capabilities
                    proxy.owner_internal_url = controller.internal_url
                discovered[executor_id] = proxy
                discovered_handles[executor_id] = ExecutorHandle(
                    executor_id=executor_id,
                    executor_type="websocket",
                    capabilities=capabilities,
                    status="ready",
                    metadata={
                        "labels": row.labels or {},
                        "platform": runtime_metadata.get("platform") or {},
                        "environment": runtime_metadata.get("environment") or {},
                        "runtime_metadata": runtime_metadata,
                        "status": row.status,
                        "owner_email": row.owner_email,
                        "shared": is_shared_owner_email(row.owner_email),
                        "owner_id": lease.owner_id,
                        "connection_epoch": int(lease.fencing_token),
                        "forwarded": True,
                    },
                )
        self._missing_self_owned_connections = {
            executor_id: first_missing
            for executor_id, first_missing in self._missing_self_owned_connections.items()
            if executor_id in observed_self_owned
        }
        for executor_id in self._connections:
            discovered.pop(executor_id, None)
            discovered_handles.pop(executor_id, None)
        stale = [
            proxy
            for executor_id, proxy in self._forwarded_by_executor.items()
            if discovered.get(executor_id) is not proxy
        ]
        local_handles = {
            executor_id: handle
            for executor_id, handle in self._handles.items()
            if not bool((handle.metadata or {}).get("forwarded"))
        }
        active_proxies = set(discovered.values())
        next_cache = {
            key: proxy for key, proxy in candidate_cache.items() if proxy in active_proxies
        }
        self._forwarded_connections = next_cache
        self._forwarded_by_executor = discovered
        self._handles = {**local_handles, **discovered_handles}
        for executor_id in discovered:
            for waiter in self._connection_waiters.pop(executor_id, set()):
                waiter.set()
        for proxy in stale:
            # Retire rather than close: the directory poll must not abort tool
            # calls that are still streaming on a proxy it happens to supersede.
            # A genuinely dead bridge drains immediately because its receive loop
            # already failed every pending call.
            await self._retire_forwarded_proxy(proxy)

    # ------------------------------------------------------------------
    # Called by the WS endpoint when an executor connects
    # ------------------------------------------------------------------

    def register_connection(
        self,
        executor_id: str,
        ws: WebSocket,
        capabilities: ExecutorCapabilities | None = None,
        *,
        ready: bool = True,
        metadata: dict[str, Any] | None = None,
        connection_owner: ExecutorConnectionOwner | None = None,
        start_receiver: bool = True,
    ) -> WebSocketExecutorConnection:
        """Register a newly connected executor.

        Returns the ``WebSocketExecutorConnection`` so the endpoint can
        drive the receiver loop.
        """
        conn = WebSocketExecutorConnection(
            ws,
            executor_id,
            capabilities or ExecutorCapabilities(),
            connection_owner=connection_owner,
            replay_connection_resolver=self._wait_for_replacement_connection,
            tool_call_started=self._tool_call_started,
            tool_call_finished=self._tool_call_finished,
        )
        conn.register_background_shell_completed_callback(self._background_shell_completed_callback)
        conn.register_tool_catalog_changed_callback(self._tool_catalog_changed_callback)
        conn.register_oauth_loopback_callback(self._oauth_loopback_callback)
        conn.register_local_model_callbacks(
            on_progress=self._local_model_progress_callback,
            on_completed=self._local_model_completed_callback,
        )
        if start_receiver:
            conn.start_receiver()

        # If this is a reconnection, close the old connection so its receiver
        # task stops and pending RPCs fail fast.  The old handle_executor_websocket
        # coroutine is in wait_until_closed(); closing the connection unblocks it.
        old = self._connections.pop(executor_id, None)
        if old is not None:
            EXECUTOR_WS_RECONNECTIONS.inc()
            _logger.info(
                "executor_ws: executor reconnected, closing previous connection",
                extra={"extra_data": {"executor_id": executor_id}},
            )
            asyncio.create_task(
                old.close(cause="ExecutorConnectionReplaced"),
                name=f"executor-old-conn-close-{executor_id}",
            )

        self._connections[executor_id] = conn
        EXECUTOR_WS_CONNECTIONS.set(len(self._connections))

        # Update or create handle
        if executor_id not in self._handles:
            self._handles[executor_id] = ExecutorHandle(
                executor_id=executor_id,
                executor_type="websocket",
                capabilities=capabilities or ExecutorCapabilities(),
                status="pending",
                metadata=metadata or {},
            )
        else:
            if not ready:
                self._handles[executor_id].status = "pending"
            if metadata:
                self._handles[executor_id].metadata = metadata

        if ready:
            self.mark_ready(
                executor_id,
                capabilities or ExecutorCapabilities(),
                metadata=metadata,
                expected_connection=conn,
            )

        return conn

    def mark_ready(
        self,
        executor_id: str,
        capabilities: ExecutorCapabilities,
        *,
        metadata: dict[str, Any] | None = None,
        expected_connection: WebSocketExecutorConnection | None = None,
    ) -> bool:
        """Mark a connected executor as fully configured and ready."""
        connection = self._connections.get(executor_id)
        if expected_connection is not None and connection is not expected_connection:
            return False
        handle = self._handles.get(executor_id)
        if handle is None:
            handle = ExecutorHandle(
                executor_id=executor_id,
                executor_type="websocket",
                capabilities=capabilities,
                status="ready",
                metadata=metadata or {},
            )
            self._handles[executor_id] = handle
        else:
            handle.capabilities = capabilities
            handle.status = "ready"
            if metadata is not None:
                handle.metadata = metadata
        if connection is not None:
            connection.capabilities = capabilities

        event = self._ready_events.get(executor_id)
        if event is not None:
            event.set()
        for waiter in self._connection_waiters.pop(executor_id, set()):
            waiter.set()
        if self._pending_browser_terminal.get(executor_id):
            self.schedule_browser_terminal_flush(executor_id)
        return True

    def unregister_connection(
        self,
        executor_id: str,
        connection: WebSocketExecutorConnection | None = None,
    ) -> None:
        """Called when an executor WebSocket disconnects."""
        conn = self._connections.get(executor_id)
        if connection is not None and conn is not connection:
            return
        conn = self._connections.pop(executor_id, None)
        EXECUTOR_WS_CONNECTIONS.set(len(self._connections))
        handle = self._handles.get(executor_id)
        if handle is not None:
            handle.status = "disconnected"
        _logger.info(
            "executor_ws: executor disconnected",
            extra={"extra_data": {"executor_id": executor_id}},
        )

    def get_handle_metadata(self, executor_id: str) -> dict[str, Any] | None:
        """Return the current metadata for a connected executor handle."""

        handle = self._handles.get(executor_id)
        if handle is None:
            return None
        return dict(handle.metadata)

    def get_handle(self, executor_id: str) -> ExecutorHandle | None:
        return self._handles.get(executor_id)

    def iter_ready_handles(self) -> tuple[ExecutorHandle, ...]:
        return tuple(handle for handle in self._handles.values() if handle.status == "ready")

    def iter_local_ready_handles(self) -> tuple[ExecutorHandle, ...]:
        return tuple(
            handle
            for executor_id, handle in self._handles.items()
            if executor_id in self._connections and handle.status == "ready"
        )

    def register_background_shell_completed_callback(self, callback: Any | None) -> None:
        """Register callback for all current and future executor shell completions."""

        self._background_shell_completed_callback = callback
        for connection in self._connections.values():
            connection.register_background_shell_completed_callback(callback)

    def register_tool_catalog_changed_callback(
        self, callback: Callable[[str, str], None] | None
    ) -> None:
        """Register callback for catalog invalidations of all current and future connections."""

        self._tool_catalog_changed_callback = callback
        for connection in self._connections.values():
            connection.register_tool_catalog_changed_callback(callback)

    def register_oauth_loopback_callback(self, callback: Any | None) -> None:
        """Register callback for all current and future OAuth loopback callbacks."""

        self._oauth_loopback_callback = callback
        for connection in self._connections.values():
            connection.register_oauth_loopback_callback(callback)

    def register_local_model_callbacks(
        self,
        *,
        on_progress: Any | None,
        on_completed: Any | None,
    ) -> None:
        """Register callbacks for all current and future executor connections."""

        self._local_model_progress_callback = on_progress
        self._local_model_completed_callback = on_completed
        for connection in self._connections.values():
            connection.register_local_model_callbacks(
                on_progress=on_progress,
                on_completed=on_completed,
            )

    def first_ready_connection(self) -> WebSocketExecutorConnection | None:
        for executor_id, conn in self._connections.items():
            handle = self._handles.get(executor_id)
            if conn.connected and handle is not None and handle.status == "ready":
                return conn
        return None

    # ------------------------------------------------------------------
    # ExecutorProvider protocol
    # ------------------------------------------------------------------

    async def spawn(self, config: ExecutorConfig) -> ExecutorHandle:
        """Wait for a remote executor to connect and send ``executor.ready``.

        For pre-registered (always-on) executors, this waits up to 30 s for
        the executor to connect.  If the executor is already connected, it
        returns immediately.
        """
        executor_id = config.executor_id

        # Already connected?
        if (
            executor_id in self._connections
            and self._connections[executor_id].connected
            and self._handles.get(executor_id) is not None
            and self._handles[executor_id].status == "ready"
        ):
            return self._handles[executor_id]

        # Wait for connection
        event = asyncio.Event()
        self._ready_events[executor_id] = event
        try:
            await asyncio.wait_for(event.wait(), timeout=30.0)
        except TimeoutError:
            self._ready_events.pop(executor_id, None)
            raise TimeoutError(
                f"Executor {executor_id} did not connect within 30 seconds"
            ) from None
        finally:
            self._ready_events.pop(executor_id, None)

        return self._handles[executor_id]

    async def get_executor(
        self, handle: ExecutorHandle
    ) -> WebSocketExecutorConnection | ForwardedExecutorConnection:
        """Return the live connection for a handle."""
        conn = self.get_ready_connection(handle.executor_id)
        if conn is None:
            raise ExecutorDisconnectedError(
                f"Executor {handle.executor_id} is not connected",
                DeliveryState.NOT_SENT,
                code="executor_disconnected",
                executor_id=handle.executor_id,
            )
        return conn

    async def cancel(self, handle: ExecutorHandle) -> None:
        """Send ``executor.cancel`` and close the connection."""
        conn = self._connections.get(handle.executor_id)
        if conn is not None and conn.connected:
            _logger.info(
                "executor_ws: sending executor.cancel",
                extra={"extra_data": {"executor_id": handle.executor_id}},
            )
            with contextlib.suppress(Exception):
                await conn.rpc_call("executor.cancel", {"reason": "cancelled"}, timeout=5.0)
            await conn.close()
        self._connections.pop(handle.executor_id, None)
        self._handles.pop(handle.executor_id, None)

    async def list_active(self) -> list[ExecutorHandle]:
        """List handles for all connected executors."""
        if self._cluster_enabled:
            await self.refresh_cluster_directory()
        return [h for h in self._handles.values() if h.status == "ready"]

    async def cleanup(self) -> None:
        """Drop controller-side websocket connections without stopping remote runtimes."""
        self._browser_terminal_shutdown = True
        tasks = list(self._browser_terminal_flush_tasks.values())
        if tasks:
            _, unfinished = await asyncio.wait(tasks, timeout=5.5)
        else:
            unfinished = set()
        if not self._persist_browser_terminal_pending():
            raise RuntimeError("Failed to persist pending browser terminal notifications")
        for task in unfinished:
            task.cancel()
        if unfinished:
            await asyncio.gather(
                *unfinished,
                return_exceptions=True,
            )
        self._browser_terminal_flush_tasks.clear()
        for executor_id, conn in list(self._connections.items()):
            _logger.info(
                "executor_ws: closing controller-side connection during cleanup",
                extra={"extra_data": {"executor_id": executor_id}},
            )
            with contextlib.suppress(Exception):
                await conn.close()
            self.unregister_connection(executor_id, conn)
        if self._cluster_refresh_task is not None:
            self._cluster_refresh_task.cancel()
            await asyncio.gather(self._cluster_refresh_task, return_exceptions=True)
            self._cluster_refresh_task = None
        for proxy in self._forwarded_connections.values():
            await proxy.close()
        for proxy in tuple(self._retiring_forwarded):
            with contextlib.suppress(Exception):
                await proxy.close()
        self._retiring_forwarded.clear()
        self._forwarded_connections.clear()
        self._forwarded_by_executor.clear()

    async def health(self) -> ProviderHealth:
        """Report health of the WebSocket executor provider."""
        connected = sum(1 for c in self._connections.values() if c.connected)
        return ProviderHealth(
            name="executor_websocket",
            status="healthy" if connected > 0 or not self._handles else "degraded",
            details={
                "connected_executors": connected,
                "registered_executors": len(self._handles),
            },
        )

    def get_local_connection(self, executor_id: str) -> WebSocketExecutorConnection | None:
        """Get only a physical connection owned by this controller."""

        conn = self._connections.get(executor_id)
        return conn if conn is not None and conn.connected else None

    async def _wait_for_replacement_connection(
        self,
        executor_id: str,
        previous: WebSocketExecutorConnection,
        timeout: float,
    ) -> WebSocketExecutorConnection | None:
        """Wait briefly for a ready same-ID connection replacing a failed transport."""

        deadline = asyncio.get_running_loop().time() + max(0.0, timeout)
        while True:
            current = self.get_local_connection(executor_id)
            handle = self._handles.get(executor_id)
            if (
                current is not None
                and current is not previous
                and handle is not None
                and handle.status == "ready"
            ):
                return current
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            waiter = asyncio.Event()
            self._connection_waiters.setdefault(executor_id, set()).add(waiter)
            try:
                await asyncio.wait_for(waiter.wait(), timeout=remaining)
            except TimeoutError:
                return None
            finally:
                waiters = self._connection_waiters.get(executor_id)
                if waiters is not None:
                    waiters.discard(waiter)
                    if not waiters:
                        self._connection_waiters.pop(executor_id, None)

    def get_connection(
        self, executor_id: str
    ) -> WebSocketExecutorConnection | ForwardedExecutorConnection | None:
        """Get a connection by executor ID (used by inference router)."""
        local = self.get_local_connection(executor_id)
        if local is not None:
            return local
        forwarded = self._forwarded_by_executor.get(executor_id)
        if forwarded is None or forwarded.closing or forwarded.retiring:
            # A retired proxy still drains its in-flight calls but must never be
            # handed out for a new dispatch.
            return None
        return forwarded

    def get_ready_connection(
        self, executor_id: str
    ) -> WebSocketExecutorConnection | ForwardedExecutorConnection | None:
        """Return a connection that completed executor configuration."""

        handle = self._handles.get(executor_id)
        if handle is None or handle.status != "ready":
            return None
        return self.get_connection(executor_id)

    async def invalidate_forwarded_connection(
        self,
        executor_id: str,
        connection: ForwardedExecutorConnection,
    ) -> None:
        """Drop one stale forwarded proxy before owner/epoch re-resolution.

        The proxy is retired rather than closed: it is removed from the registry
        so the next call resolves a fresh transport, while calls already in
        flight on it (belonging to other sessions) are allowed to finish.
        """

        async with self._cluster_refresh_lock:
            proxy = self._forwarded_by_executor.get(executor_id)
            if proxy is not connection:
                return
            self._forwarded_by_executor.pop(executor_id, None)
            for key, candidate in tuple(self._forwarded_connections.items()):
                if candidate is connection:
                    self._forwarded_connections.pop(key, None)
            await self._retire_forwarded_proxy(connection)

    async def _retire_forwarded_proxy(self, proxy: ForwardedExecutorConnection) -> None:
        """Retire one proxy and keep it tracked until it finishes draining."""

        same_executor = [
            candidate
            for candidate in self._retiring_forwarded
            if candidate.executor_id == proxy.executor_id
        ]
        while (
            len(same_executor) >= _MAX_RETIRING_FORWARDED_PROXIES_PER_EXECUTOR
            or len(self._retiring_forwarded) >= _MAX_RETIRING_FORWARDED_PROXIES
        ):
            candidates = same_executor or list(self._retiring_forwarded)
            oldest = min(
                candidates,
                key=lambda candidate: candidate.retirement_started_at or 0.0,
            )
            self._retiring_forwarded.discard(oldest)
            await oldest.close()
            same_executor = [candidate for candidate in same_executor if candidate is not oldest]
            _logger.warning(
                "executor_ws: evicted oldest retiring forwarded proxy",
                extra={
                    "extra_data": {
                        "executor_id": oldest.executor_id,
                        "owner_id": oldest.owner_id,
                        "epoch": oldest.epoch,
                    }
                },
            )
        self._retiring_forwarded.add(proxy)
        await proxy.retire()
        task = proxy.drain_task
        if task is None:
            self._retiring_forwarded.discard(proxy)
            return

        def drained(done: asyncio.Task[None]) -> None:
            self._retiring_forwarded.discard(proxy)
            if not done.cancelled() and done.exception() is not None:
                _logger.warning(
                    "executor_ws: forwarded proxy drain failed",
                    extra={
                        "extra_data": {
                            "executor_id": proxy.executor_id,
                            "owner_id": proxy.owner_id,
                            "epoch": proxy.epoch,
                            "error_type": type(done.exception()).__name__,
                        }
                    },
                )

        task.add_done_callback(drained)

    async def notify_browser_session_terminal(
        self,
        executor_ids: list[str],
        owner: dict[str, Any],
    ) -> None:
        scope_id = str(owner.get("execution_scope_id") or "")
        if not scope_id:
            return
        for executor_id in executor_ids:
            self._pending_browser_terminal.setdefault(executor_id, {})[scope_id] = dict(owner)
            if not self._persist_browser_terminal_pending():
                raise RuntimeError("Failed to persist browser terminal notification before enqueue")
            self.schedule_browser_terminal_flush(executor_id)

    def schedule_browser_terminal_flush(self, executor_id: str) -> None:
        if self._browser_terminal_shutdown:
            return
        task = self._browser_terminal_flush_tasks.get(executor_id)
        if task is not None and not task.done():
            return
        task = asyncio.create_task(
            self._run_browser_terminal_flush(executor_id),
            name=f"browser-terminal-flush-{executor_id}",
        )
        self._browser_terminal_flush_tasks[executor_id] = task

        def flush_done(done: asyncio.Future[None]) -> None:
            self._browser_terminal_flush_done(executor_id, cast(asyncio.Task[None], done))

        task.add_done_callback(flush_done)

    def _browser_terminal_flush_done(
        self,
        executor_id: str,
        task: asyncio.Task[None],
    ) -> None:
        if self._browser_terminal_flush_tasks.get(executor_id) is task:
            self._browser_terminal_flush_tasks.pop(executor_id, None)
        if not task.cancelled() and task.exception() is not None:
            _logger.warning(
                "executor_ws: browser terminal retry worker failed",
                extra={"extra_data": {"executor_id": executor_id}},
                exc_info=task.exception(),
            )
        if (
            self._pending_browser_terminal.get(executor_id)
            and self.get_connection(executor_id) is not None
        ):
            self.schedule_browser_terminal_flush(executor_id)

    async def _run_browser_terminal_flush(self, executor_id: str) -> None:
        retry_delay = 0.25
        while self._pending_browser_terminal.get(executor_id):
            if self.get_connection(executor_id) is None:
                return
            await self.flush_browser_terminal_notifications(executor_id)
            if self._pending_browser_terminal.get(executor_id):
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 5.0)

    async def flush_browser_terminal_notifications(self, executor_id: str) -> None:
        lock = self._browser_terminal_flush_locks.setdefault(executor_id, asyncio.Lock())
        async with lock:
            conn = self.get_connection(executor_id)
            pending = self._pending_browser_terminal.get(executor_id)
            if conn is None or not pending:
                return

            async def deliver(
                scope_id: str,
                owner: dict[str, Any],
            ) -> tuple[str, bool]:
                try:
                    result = await conn.isolated_rpc_call(
                        "browser.session_terminal",
                        {"owner": owner},
                        timeout=5.0,
                    )
                    current_pending = self._pending_browser_terminal.get(executor_id, {})
                    current_connection = self.get_connection(executor_id)
                    return (
                        scope_id,
                        result.get("complete") is True
                        and current_connection is conn
                        and current_pending.get(scope_id) == owner,
                    )
                except Exception:
                    _logger.warning(
                        "executor_ws: browser terminal notification deferred",
                        extra={
                            "extra_data": {
                                "executor_id": executor_id,
                                "execution_scope_id": scope_id,
                            }
                        },
                        exc_info=True,
                    )
                    return scope_id, False

            results = await asyncio.gather(
                *(deliver(scope_id, owner) for scope_id, owner in list(pending.items()))
            )
            for scope_id, complete in results:
                if complete:
                    pending.pop(scope_id, None)
            if not pending:
                self._pending_browser_terminal.pop(executor_id, None)
            self._persist_browser_terminal_pending()

    def _load_browser_terminal_pending(self) -> dict[str, dict[str, dict[str, Any]]]:
        path = self._browser_terminal_state_path
        if path is None or not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            _logger.warning("executor_ws: failed to load browser terminal state", exc_info=True)
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(executor_id): {
                str(scope_id): dict(owner)
                for scope_id, owner in scopes.items()
                if isinstance(owner, dict)
            }
            for executor_id, scopes in raw.items()
            if isinstance(scopes, dict)
        }

    def _persist_browser_terminal_pending(self) -> bool:
        path = self._browser_terminal_state_path
        if path is None:
            return True
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = path.with_suffix(f"{path.suffix}.tmp")
            temp_path.write_text(
                json.dumps(self._pending_browser_terminal, sort_keys=True),
                encoding="utf-8",
            )
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, path)
            return True
        except OSError:
            _logger.error("executor_ws: failed to persist browser terminal state", exc_info=True)
            return False

    async def wait_for_connection(
        self,
        executor_id: str,
        *,
        timeout: float | None = None,
        failed_connection: WebSocketExecutorConnection | ForwardedExecutorConnection | None = None,
        delivery_state: DeliveryState | str = DeliveryState.NOT_SENT,
        accepted_unknown_replay_safe: bool = False,
        failed_generation: int | None = None,
        failed_owner_id: str | None = None,
        failed_epoch: int | None = None,
        require_recovered_connection: bool = False,
        cancel_event: asyncio.Event | None = None,
        execution_fence: Any | None = None,
    ) -> WebSocketExecutorConnection | ForwardedExecutorConnection | None:
        """Wait for an eligible same-ID transport under delivery-certainty rules."""

        state = DeliveryState(delivery_state)
        deadline = asyncio.get_running_loop().time() + (
            timeout if timeout is not None else executor_reconnect_retry_budget_seconds()
        )
        event = asyncio.Event()
        refresh_delay = 0.1
        self._connection_waiters.setdefault(executor_id, set()).add(event)
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError
                if execution_fence is not None:
                    await execution_fence.assert_current()
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return None
                if self._cluster_enabled:
                    refresh_task = asyncio.create_task(self.refresh_cluster_directory())
                    cancel_task = (
                        asyncio.create_task(cancel_event.wait())
                        if cancel_event is not None
                        else None
                    )
                    refresh_waiters: set[asyncio.Task[Any]] = {refresh_task}
                    if cancel_task is not None:
                        refresh_waiters.add(cancel_task)
                    done, pending = await asyncio.wait(
                        refresh_waiters,
                        timeout=min(
                            remaining,
                            _CONNECTION_DIRECTORY_REFRESH_SLICE_SECONDS,
                        ),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for pending_task in pending:
                        pending_task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if cancel_task is not None and cancel_task in done:
                        refresh_task.cancel()
                        await asyncio.gather(refresh_task, return_exceptions=True)
                        raise asyncio.CancelledError
                    if refresh_task not in done:
                        continue
                    await refresh_task
                conn = self.get_ready_connection(executor_id)
                if self._connection_is_retry_eligible(
                    executor_id,
                    conn,
                    failed_connection=failed_connection,
                    delivery_state=state,
                    accepted_unknown_replay_safe=accepted_unknown_replay_safe,
                    failed_generation=failed_generation,
                    failed_owner_id=failed_owner_id,
                    failed_epoch=failed_epoch,
                    require_recovered_connection=require_recovered_connection,
                ):
                    return conn
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return None
                event.clear()
                try:
                    await asyncio.wait_for(
                        event.wait(),
                        timeout=min(remaining, refresh_delay),
                    )
                except TimeoutError:
                    refresh_delay = min(refresh_delay * 2, 1.0)
                    continue
        finally:
            waiters = self._connection_waiters.get(executor_id)
            if waiters is not None:
                waiters.discard(event)
                if not waiters:
                    self._connection_waiters.pop(executor_id, None)

    def _connection_is_retry_eligible(
        self,
        executor_id: str,
        connection: WebSocketExecutorConnection | ForwardedExecutorConnection | None,
        *,
        failed_connection: WebSocketExecutorConnection | ForwardedExecutorConnection | None,
        delivery_state: DeliveryState,
        accepted_unknown_replay_safe: bool,
        failed_generation: int | None,
        failed_owner_id: str | None,
        failed_epoch: int | None,
        require_recovered_connection: bool,
    ) -> bool:
        if connection is None:
            return False
        if isinstance(connection, ForwardedExecutorConnection) and (
            connection.closing or connection.retiring
        ):
            return False
        if connection is failed_connection and require_recovered_connection:
            breaker = getattr(connection, "breaker", None)
            opened_at = getattr(breaker, "opened_at", None)
            recovery_timeout = getattr(breaker, "recovery_timeout", None)
            if (
                opened_at is not None
                and isinstance(recovery_timeout, int | float)
                and datetime.now(UTC) - opened_at < timedelta(seconds=recovery_timeout)
            ):
                return False
        if delivery_state is DeliveryState.NOT_SENT:
            return True
        if connection is failed_connection:
            return False
        if delivery_state is DeliveryState.ACCEPTED_UNKNOWN and accepted_unknown_replay_safe:
            return True
        handle = self._handles.get(executor_id)
        metadata = dict(handle.metadata or {}) if handle is not None else {}
        candidate_generation = metadata.get("generation")
        if not isinstance(candidate_generation, int):
            candidate_generation = metadata.get("active_executor_generation")
        if not isinstance(candidate_generation, int):
            candidate_generation = None
        candidate_owner_id: str | None
        candidate_epoch: int | None
        if isinstance(connection, ForwardedExecutorConnection):
            candidate_owner_id = connection.owner_id
            candidate_epoch = connection.epoch
        else:
            owner = connection.connection_owner
            candidate_owner_id = owner.owner_id if owner is not None else None
            candidate_epoch = owner.epoch if owner is not None else None
        comparisons = [
            candidate != failed
            for candidate, failed in (
                (candidate_generation, failed_generation),
                (candidate_owner_id, failed_owner_id),
                (candidate_epoch, failed_epoch),
            )
            if candidate is not None and failed is not None
        ]
        return bool(comparisons) and any(comparisons)

    async def get_lsp_status(
        self,
        handle: ExecutorHandle,
        *,
        source: dict[str, Any] | None = None,
    ) -> LSPStatusReport:
        """Return normalized LSP status for a websocket-backed executor."""
        runtime_metadata = (handle.metadata or {}).get("runtime_metadata") or {}
        configure_capabilities = runtime_metadata.get("configure_capabilities") or []
        config_source = source or {}
        if not bool(config_source.get("lsp_enabled", True)):
            return build_lsp_unavailable_report(
                executor_id=handle.executor_id,
                executor_type=handle.executor_type,
                source=config_source,
                state="disabled",
            )
        conn = self.get_connection(handle.executor_id)
        if conn is None:
            return build_lsp_unavailable_report(
                executor_id=handle.executor_id,
                executor_type=handle.executor_type,
                source=config_source,
                state="unavailable",
                warning="Executor is not connected.",
            )
        if LSP_STATUS_CAPABILITY not in configure_capabilities:
            return build_lsp_unavailable_report(
                executor_id=handle.executor_id,
                executor_type=handle.executor_type,
                source=config_source,
                state="unsupported",
                warning="Executor does not support LSP status.",
                supported=False,
            )
        try:
            result = await conn.lsp_status()
            report = LSPStatusReport.model_validate(result)
            return report.model_copy(
                update={
                    "executor_id": handle.executor_id,
                    "executor_type": handle.executor_type,
                }
            )
        except Exception:
            _logger.debug(
                "executor_ws: lsp.status failed",
                extra={"extra_data": {"executor_id": handle.executor_id}},
                exc_info=True,
            )
            return build_lsp_unavailable_report(
                executor_id=handle.executor_id,
                executor_type=handle.executor_type,
                source=config_source,
                state="unavailable",
                warning="Timed out or failed to fetch LSP status.",
            )

    def owns_connection(self, executor_id: str, connection: WebSocketExecutorConnection) -> bool:
        """Return whether the given connection is still current for an executor."""
        return self._connections.get(executor_id) is connection
