"""Standalone executor runner for remote tool and inference proxying."""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import hashlib
import logging
import os
import platform
import sqlite3
import ssl
import sys
import threading
import traceback
import uuid
from builtins import BaseExceptionGroup
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, perf_counter
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from websockets.exceptions import ConnectionClosed

from cognis import json_codec as json
from cognis.executor.call_journal import MAX_STORED_RESULT_BYTES, CallJournal
from cognis.executor.component_registry import component_available, load_component
from cognis.executor.config import get_config_paths
from cognis.executor.inference_types import json_safe_inference_payload
from cognis.executor.program_runtime import ProgramRuntime, ProgramRuntimeError
from cognis.executor.resources import ExecutorResourceCollector
from cognis.executor.runtime_capability_probe import collect_runtime_capabilities
from cognis.executor.speech_streams import ExecutorSpeechStreams
from cognis.executor.tool_definitions_runtime import (
    executor_tool_definitions,
    executor_tool_handlers,
    office_executor_tool_definitions,
)
from cognis.executor.tool_resolution import filter_tools_by_executor
from cognis.executor.unary_dedup import UnaryCallConflict, UnaryDedupCache
from cognis.executor.usage_observer import (
    ExecutorUsageCancelled,
    ExecutorUsageObserver,
    executor_observer,
)
from cognis.executor_transport import (
    CHUNKED_JSON_PROTOCOL,
    EXECUTOR_WS_MAX_MESSAGE_BYTES,
    JSONMessageReceiver,
    JSONMessageSender,
)
from cognis.models.config import ImageInput
from cognis.models.executor_calls import EXECUTOR_CALL_SNAPSHOT_MAX_ACTIVE
from cognis.models.executor_inference import resolve_executor_local_inference_config
from cognis.models.executor_resources import ExecutorRuntimeResourceSnapshot
from cognis.models.local_models import (
    OLLAMA_MANAGED_ENDPOINT,
    OllamaRuntimeModelRequest,
    OllamaRuntimeStartRequest,
)
from cognis.models.program import (
    PROGRAM_APPROVAL_RESULT_GRACE_SECONDS,
    PROGRAM_ENVIRONMENTS_PROTOCOL,
    PROGRAM_FULL_RESULTS_PROTOCOL,
)
from cognis.models.runtime_capabilities import RuntimeCapabilityReport
from cognis.models.tool import (
    BACKGROUND_SHELL_STOP_PROTOCOL,
    MCP_CREDENTIAL_BINDING_PROTOCOL,
    ExecutorConfig,
    MCPServerConfig,
    ToolCall,
    ToolDefinition,
    ToolResult,
    ToolSource,
)
from cognis.providers.circuit_breaker import CircuitBreakerError
from cognis.providers.llm.stt_segments import STT_SEGMENTS_PROTOCOL
from cognis.providers.llm.terminal import LLMStreamTerminal, response_incomplete_details
from cognis.tools.executor.browser.handlers import build_manager_from_config
from cognis.tools.executor.browser.manager import (
    BROWSER_MANAGER_KEY,
    BrowserLifecycleError,
    BrowserManager,
    BrowserManagerCleanupRetainer,
    BrowserSessionOwner,
)
from cognis.tools.executor.file_freshness import _FILE_FRESHNESS_KEY, get_file_freshness_tracker
from cognis.tools.executor.lsp import (
    LSP_MANAGER_KEY,
    LSP_STATUS_CAPABILITY,
    build_lsp_manager,
    build_lsp_status_report,
    cleanup_lsp_manager,
    resolve_lsp_runtime_config,
)
from cognis.tools.executor.officecli import (
    OFFICECLI_RUNTIME_METADATA_KEY,
    ensure_officecli,
    resolve_officecli_runtime_config,
)
from cognis.tools.executor.project_context import (
    INTERNAL_PROJECT_CONTEXT_PROBE_TOOL,
    handle_project_context_probe,
)
from cognis.tools.executor.shell import (
    SHELL_MANAGER_KEY,
    BackgroundShellCompletionCallback,
    cleanup_shell_manager,
    list_background_shell_statuses,
    notify_pending_background_shell_completions,
    set_background_shell_completion_callback,
    stop_background_shell_for_user,
)
from cognis.tools.registry import ToolBackgroundControl, ToolBackgroundRequestOutcome

logger = logging.getLogger("cognis.executor.runner")
_PROGRAM_RPC_ACTIVE_TIMEOUT_SECONDS = 300.0

# Resolve the common MCP runtime only when a configure request supplies servers.
MCPClient = Any


class _UnavailableMCPError(RuntimeError):
    """Placeholder replaced with the MCP SDK error class when loaded."""


MCPClientError: Any = _UnavailableMCPError


async def _invoke_with_timeout(
    tool_name: str,
    timeout_seconds: float | None,
    invoke: Callable[[], Awaitable[Any]],
) -> Any:
    """Let PTC's active-time runtime budget own Python cell deadlines."""
    if tool_name == "python_execute" or not timeout_seconds:
        return await invoke()
    return await asyncio.wait_for(invoke(), timeout=timeout_seconds)


@dataclass(slots=True)
class _ProgramRPCWaiter:
    """Per-child reverse RPC deadline, paused only for its live approval wait."""

    future: asyncio.Future[dict[str, Any]]
    connection_id: int
    program_id: str
    execution_id: str
    sequence: int
    active_remaining: float = _PROGRAM_RPC_ACTIVE_TIMEOUT_SECONDS
    status: str = "running"
    active_started_at: float = field(default_factory=monotonic)
    approval_deadline: float | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    disconnected: bool = False

    def update_status(self, params: dict[str, Any]) -> None:
        if (
            params.get("program_id") != self.program_id
            or params.get("execution_id") != self.execution_id
            or params.get("sequence") != self.sequence
        ):
            return
        status = params.get("status")
        if status not in {"awaiting_approval", "running"} or status == self.status:
            return

        now = monotonic()
        if self.status == "running":
            self.active_remaining = max(0.0, self.active_remaining - (now - self.active_started_at))
        self.status = status
        if status == "awaiting_approval":
            try:
                approval_timeout = float(params["approval_timeout_seconds"])
            except (KeyError, TypeError, ValueError):
                self.approval_deadline = None
            else:
                self.approval_deadline = (
                    now + max(0.0, approval_timeout) + PROGRAM_APPROVAL_RESULT_GRACE_SECONDS
                )
        else:
            self.approval_deadline = None
            self.active_started_at = now
        self.changed.set()

    def remaining_timeout(self) -> float | None:
        if self.disconnected:
            raise ConnectionError("Controller connection closed during program tool call")
        if self.status == "awaiting_approval":
            if self.approval_deadline is None:
                return None
            return max(0.0, self.approval_deadline - monotonic())
        return max(0.0, self.active_remaining - (monotonic() - self.active_started_at))


def _mcp_module() -> Any:
    from importlib import import_module

    global MCPClientError
    module = import_module("cognis.mcp_runtime")
    if MCPClientError is _UnavailableMCPError:
        MCPClientError = module.MCPClientError
    return module


def _safe_message(value: str, *, limit: int = 500) -> str:
    return str(_mcp_module()._safe_message(value, limit=limit))


def build_mcp_client(*args: Any, **kwargs: Any) -> Any:
    return _mcp_module().build_mcp_client(*args, **kwargs)


def mcp_tools_to_definitions(*args: Any, **kwargs: Any) -> Any:
    return _mcp_module().mcp_tools_to_definitions(*args, **kwargs)


def runtime_mcp_server_key(*args: Any, **kwargs: Any) -> Any:
    return _mcp_module().runtime_mcp_server_key(*args, **kwargs)


def validate_unique_server_names(*args: Any, **kwargs: Any) -> Any:
    return _mcp_module().validate_unique_server_names(*args, **kwargs)


_HEARTBEAT_INTERVAL = 15
_RECONNECT_BASE = 1.0
_RECONNECT_MAX = 60.0
_MCP_PREPARE_TOTAL_TIMEOUT_SECONDS = 90.0
_RUNTIME_METADATA_SCHEMA_VERSION = 1
# Terminal tool results retained in memory so the controller can fetch an
# outcome after reconnecting to this same executor process.
_MAX_RETAINED_CALL_RESULTS = 256
# Accepted call IDs retained to prove whether a call ever reached this process.
# Only identifiers are stored, so this stays cheap while covering far more
# history than the retained results.
_MAX_ACCEPTED_CALL_IDS = 8192
# Byte ceilings for retained results. A single oversized result is not retained
# at all (it reports terminal_result_unavailable, never "never ran"), and the
# aggregate is bounded so a mobile executor cannot exhaust memory.
_MAX_RETAINED_RESULT_BYTES = 2 * 1024 * 1024
_MAX_RETAINED_RESULTS_TOTAL_BYTES = 32 * 1024 * 1024
# Results are retained only long enough to survive a reconnect. Bounding the
# lifetime also stops sensitive payloads from residing for the process lifetime.
_RETAINED_RESULT_TTL_SECONDS = 600.0
# Memory bound for results sent within the keepalive window; when the
# connection closes within it, they become dead letters.
_MAX_UNCONFIRMED_RESULT_BYTES = 64 * 1024 * 1024
_OAUTH_LOOPBACK_DEFAULT_TTL_SECONDS = 600
_OAUTH_LOOPBACK_MAX_TTL_SECONDS = 900
_OAUTH_LOOPBACK_CALLBACK_PATH = "/oauth/callback"
_LOCAL_INFERENCE_START_METHODS = {
    "llm.complete",
    "llm.discover_models",
    "llm.discover_voices",
    "llm.image_generate",
    "llm.video",
    "llm.transcribe",
    "llm.synthesize",
    "local_model.show",
    "local_model.operation.start",
}


def _env_float(name: str, default: float, *, minimum: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %.1f", name, raw, default)
        return default
    if minimum is not None:
        return max(minimum, value)
    return value


def _coerce_bounded_int(
    value: Any,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


_WS_PING_INTERVAL_SECONDS = _env_float(
    "COGNIS_EXECUTOR_WS_PING_INTERVAL_SECONDS",
    30.0,
    minimum=1.0,
)
_WS_PING_TIMEOUT_SECONDS = _env_float(
    "COGNIS_EXECUTOR_WS_PING_TIMEOUT_SECONDS",
    90.0,
    minimum=1.0,
)
_EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS = _env_float(
    "COGNIS_EXECUTOR_EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS",
    5.0,
    minimum=1.0,
)
_EVENT_LOOP_WATCHDOG_TIMEOUT_SECONDS = _env_float(
    "COGNIS_EXECUTOR_EVENT_LOOP_WATCHDOG_TIMEOUT_SECONDS",
    45.0,
    minimum=5.0,
)
_RESOURCE_SNAPSHOT_INTERVAL_SECONDS = _env_float(
    "COGNIS_EXECUTOR_RESOURCE_SNAPSHOT_INTERVAL_SECONDS",
    60.0,
    minimum=15.0,
)


class _EventLoopWatchdog:
    """Force process recovery when the executor event loop stops scheduling."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        interval_seconds: float,
        timeout_seconds: float,
        exit_process: Callable[[int], object] = os._exit,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._loop = loop
        self._loop_thread_id = threading.get_ident()
        self._interval_seconds = interval_seconds
        self._timeout_seconds = timeout_seconds
        self._exit_process = exit_process
        self._clock = clock
        self._last_ack = clock()
        self._ack_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="cognis-executor-event-loop-watchdog",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._interval_seconds + 1.0)

    def acknowledge(self) -> None:
        with self._ack_lock:
            self._last_ack = self._clock()

    def poll_once(self) -> bool:
        """Schedule an acknowledgement; return false after fatal timeout."""
        with self._ack_lock:
            elapsed = self._clock() - self._last_ack
        if elapsed > self._timeout_seconds:
            frame = sys._current_frames().get(self._loop_thread_id)
            stack: list[dict[str, str | int]] = []
            while frame is not None and len(stack) < 64:
                stack.append(
                    {
                        "file": frame.f_code.co_filename,
                        "line": frame.f_lineno,
                        "function": frame.f_code.co_name,
                    }
                )
                frame = frame.f_back
            logger.critical(
                "Executor event loop unresponsive for %.1fs; forcing process restart; "
                "event_loop_stack=%s",
                elapsed,
                json.dumps(stack),
            )
            self._exit_process(70)
            return False
        try:
            self._loop.call_soon_threadsafe(self.acknowledge)
        except RuntimeError:
            return False
        return True

    def _run(self) -> None:
        while not self._stop.wait(self._interval_seconds):
            if not self.poll_once():
                return


def _contains_process_exit_exception(exc: BaseException) -> bool:
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_contains_process_exit_exception(child) for child in exc.exceptions)
    return False


def _is_pure_cancellation_exception(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.CancelledError):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(
            _is_pure_cancellation_exception(child) for child in exc.exceptions
        )
    return False


def _should_reraise_isolated_exception(exc: BaseException) -> bool:
    """Return whether isolation code must not suppress this BaseException."""

    return _contains_process_exit_exception(exc) or _is_pure_cancellation_exception(exc)


def _safe_base_exception_message(exc: BaseException, *, limit: int = 500) -> str:
    """Build a redacted, compact message for ExceptionGroup/BaseException errors."""

    if isinstance(exc, BaseExceptionGroup):
        parts = [
            f"{type(exc).__name__}: {_safe_message(str(exc), limit=limit)}",
        ]
        for child in exc.exceptions[:3]:
            parts.append(f"{type(child).__name__}: {_safe_message(str(child), limit=limit)}")
        if len(exc.exceptions) > 3:
            parts.append(f"... {len(exc.exceptions) - 3} more sub-exception(s)")
        return _safe_message("; ".join(parts), limit=limit)
    return _safe_message(str(exc), limit=limit)


def _mcp_tool_contracts(tools: list[ToolDefinition]) -> list[str]:
    return sorted(
        json.dumps(tool.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        for tool in tools
    )


def _websocket_close_metadata(ws: Any, exc: BaseException | None = None) -> dict[str, Any]:
    """Return bounded transport close details without exposing payload data."""

    close = getattr(exc, "rcvd", None) if exc is not None else None
    code = getattr(close, "code", None)
    reason = getattr(close, "reason", None)
    if code is None:
        code = getattr(ws, "close_code", None)
    if reason is None:
        reason = getattr(ws, "close_reason", None)
    return {
        "close_code": code if isinstance(code, int) else None,
        "close_reason": _safe_message(reason, limit=200) if isinstance(reason, str) else None,
    }


def _build_browser_manager(browser_config: dict[str, Any]) -> BrowserManager | None:
    """Build a BrowserManager from the browser config block.

    Returns ``None`` when browser is disabled so callers can skip the
    BROWSER_MANAGER_KEY assignment gracefully. An invalid browser setting
    (``ValueError``) fails the configure, which keeps the previous runtime and
    reports the error, instead of silently leaving the executor without a browser.
    """
    try:
        if not browser_config.get("enabled", True):
            return None
        return build_manager_from_config({"browser": browser_config})
    except ValueError:
        raise
    except Exception as exc:
        logger.warning("executor: failed to build BrowserManager: %s", exc)
        return None


def _build_environment_payload() -> dict[str, str]:
    """Capture executor-local environment metadata for controller guidance."""

    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    return {
        "user": user,
        "home": str(Path.home()),
        "cwd": os.getcwd(),
        "hostname": platform.node(),
        "source": "executor_runtime",
        "observed_at": datetime.now(UTC).isoformat(),
    }


def _build_platform_payload() -> dict[str, str]:
    """Capture stable executor platform metadata."""

    return {
        "os": platform.system().lower(),
        "arch": platform.machine().lower(),
        "python": platform.python_version(),
    }


def _same_turn_tool_call_identity(params: dict[str, Any]) -> tuple[tuple[str, str], str] | None:
    """Return provider-neutral turn scope and exact-call key."""

    runtime_metadata = params.get("runtime_metadata")
    if not isinstance(runtime_metadata, dict):
        return None
    turn_id = runtime_metadata.get("turn_id")
    execution_scope_id = params.get("execution_scope_id")
    tool_name = params.get("tool_name")
    if (
        not isinstance(turn_id, str)
        or not turn_id
        or not isinstance(execution_scope_id, str)
        or not execution_scope_id
        or not isinstance(tool_name, str)
        or not tool_name
    ):
        return None
    turn_scope = (execution_scope_id, turn_id)
    return turn_scope, json.dumps(
        {
            "execution_scope_id": execution_scope_id,
            "turn_id": turn_id,
            "tool_name": tool_name,
            "arguments": params.get("arguments", {}),
            **(
                {"executor_retry_attempt": runtime_metadata["executor_retry_attempt"]}
                if tool_name == "bash" and runtime_metadata.get("executor_retry_attempt", 0) > 0
                else {}
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _same_turn_tool_call_key(params: dict[str, Any]) -> str | None:
    """Return only the exact-call portion of a same-turn duplicate identity."""

    identity = _same_turn_tool_call_identity(params)
    return identity[1] if identity is not None else None


class _SameTurnToolCallDeduplicator:
    """Reject concurrent exact calls within one execution scope and turn."""

    def __init__(self) -> None:
        self._seen_keys: OrderedDict[tuple[str, str], dict[str, str]] = OrderedDict()
        self._digest_key = os.urandom(32)
        self._max_turn_scopes = 4096

    def original_call_id(self, params: dict[str, Any]) -> str | None:
        identity = _same_turn_tool_call_identity(params)
        if identity is None:
            return None
        turn_scope, canonical_identity = identity
        duplicate_key = hashlib.blake2b(
            canonical_identity.encode("utf-8"),
            key=self._digest_key,
            digest_size=16,
        ).hexdigest()
        seen_calls = self._seen_keys.setdefault(turn_scope, {})
        self._seen_keys.move_to_end(turn_scope)
        while len(self._seen_keys) > self._max_turn_scopes:
            self._seen_keys.popitem(last=False)
        call_id = str(params.get("call_id", "unknown"))
        original_call_id = seen_calls.get(duplicate_key)
        if original_call_id is None:
            seen_calls[duplicate_key] = call_id
        return original_call_id

    def release(self, params: dict[str, Any]) -> None:
        """Release a completed call so failed calls can be retried in the same turn.

        The controller owns durable same-turn deduplication and records only
        successful non-read-only calls. The executor can only safely suppress
        an exact call while its original execution is still in flight.
        """

        identity = _same_turn_tool_call_identity(params)
        if identity is None:
            return
        turn_scope, canonical_identity = identity
        seen_calls = self._seen_keys.get(turn_scope)
        if seen_calls is None:
            return
        duplicate_key = hashlib.blake2b(
            canonical_identity.encode("utf-8"),
            key=self._digest_key,
            digest_size=16,
        ).hexdigest()
        call_id = str(params.get("call_id", "unknown"))
        if seen_calls.get(duplicate_key) != call_id:
            return
        del seen_calls[duplicate_key]
        if not seen_calls:
            del self._seen_keys[turn_scope]


class _ConnectionSender:
    """Serialize sends for one physical WebSocket connection."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.transport = JSONMessageSender(self._send_frame)
        self.retired = False

    def retire(self) -> None:
        self.retired = True

    async def send(self, payload: str) -> None:
        if self.retired:
            raise RuntimeError("executor connection sender retired")
        send_started = False

        def mark_started() -> None:
            nonlocal send_started
            send_started = True

        try:
            await self.transport.send(payload, on_send_started=mark_started)
        except BaseException:
            if send_started:
                self.retire()
                with contextlib.suppress(Exception):
                    await self.ws.close(code=1011, reason="executor send interrupted")
            raise

    async def _send_frame(self, payload: str) -> None:
        if self.retired:
            raise RuntimeError("executor connection sender retired")
        await self.ws.send(payload)


class ExecutorRunner:
    """Thin remote hand for tool execution and inference proxying."""

    def __init__(self, config: ExecutorConfig, *, call_journal: CallJournal | None = None) -> None:
        self.config = config
        self._call_journal = call_journal
        self.executor_instance_id = uuid.uuid4().hex
        self._call_snapshot_seq = 0
        self._call_records: dict[str, dict[str, Any]] = {}
        self._terminal_call_records: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._active_calls: dict[str, asyncio.Task[Any]] = {}
        self._speech_streams = ExecutorSpeechStreams()
        self._pending_program_rpcs: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._program_rpc_waiters: dict[str, _ProgramRPCWaiter] = {}
        self._program_runtime = ProgramRuntime(executor_id=config.executor_id)
        self._current_ws: Any | None = None
        self._background_controls: dict[str, ToolBackgroundControl] = {}
        # Tool executions outlive one websocket so an unstable network cannot
        # destroy work in progress. Results are retained briefly so the
        # controller can fetch them after reconnecting to this same process.
        self._durable_tool_tasks: dict[str, asyncio.Task[Any]] = {}
        self._completed_call_results: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._retained_result_bytes: dict[str, int] = {}
        self._retained_result_expiry: dict[str, float] = {}
        # Results sent within the keepalive window, by call ID: send time,
        # encoded size and result, oldest first.
        self._unconfirmed_results: dict[str, tuple[float, int, dict[str, Any]]] = {}
        self._unconfirmed_bytes = 0
        # Every call this process ever accepted. Only this ledger can prove a
        # call never ran, which is what lets the controller safely retry. It is
        # bounded, so overflow is tracked explicitly: once IDs are dropped the
        # executor must stop claiming a call is unknown.
        self._accepted_call_ids: OrderedDict[str, None] = OrderedDict()
        self._accepted_call_ids_overflowed = False
        self._unary_dedup = UnaryDedupCache()
        self._unary_dedup_requests: dict[str, tuple[str, str]] = {}
        self._replay_safe_tasks: dict[str, asyncio.Task[Any]] = {}
        self._replay_safe_digests: dict[str, str] = {}
        self._replay_safe_owners: OrderedDict[str, tuple[Any, str | None]] = OrderedDict()
        self._terminal_send_tasks: set[asyncio.Task[Any]] = set()
        self._same_turn_tool_call_deduplicator = _SameTurnToolCallDeduplicator()
        self._connection_handler_tasks: set[asyncio.Task[Any]] = set()
        self._running = True
        self._configured = False
        self._reconnect_delay = _RECONNECT_BASE
        self._runtime_state = "offline"
        self._config_version = 0
        self._tool_handlers: dict[str, Any] = {}
        self._configured_tool_definitions: list[ToolDefinition] = []
        self._mcp_clients: dict[str, MCPClient] = {}
        self._mcp_client_active_calls: dict[str, int] = {}
        self._mcp_credential_revisions: dict[str, dict[str, str | int]] = {}
        self._runtime_config_lock = asyncio.Lock()
        self._inference_handler: Any | None = None
        self._local_inference_enabled = True
        self._ollama_runtime_handler: Any | None = None
        self._channel_handler: Any | None = None
        self._runtime_metadata: dict[str, Any] = {}
        self._capability_report: RuntimeCapabilityReport | None = None
        self._resource_collector = ExecutorResourceCollector()
        self._resource_snapshot: dict[str, Any] | None = None
        self._resource_snapshot_collected_at: float | None = None
        self._background_shell_completion_callback: BackgroundShellCompletionCallback | None = None
        self._started_at = perf_counter()
        self._connection_senders: dict[int, _ConnectionSender] = {}
        self._retired_sender_ids: set[int] = set()
        self._oauth_loopback_listeners: dict[str, dict[str, Any]] = {}
        self._browser_cleanup_retainer = BrowserManagerCleanupRetainer()

    def stop(self) -> None:
        """Request a graceful shutdown from a signal handler or embedding host."""
        self._running = False

    async def run(self) -> None:
        if self._call_journal is None:
            namespace = hashlib.sha256(
                f"{self.config.controller_url}\0{self.config.executor_id}".encode()
            ).hexdigest()
            self._call_journal = CallJournal.from_environment(
                get_config_paths().data_dir / "receipts" / namespace / "dead_letters.sqlite3"
            )
        watchdog = _EventLoopWatchdog(
            asyncio.get_running_loop(),
            interval_seconds=_EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS,
            timeout_seconds=_EVENT_LOOP_WATCHDOG_TIMEOUT_SECONDS,
        )
        watchdog.start()
        try:
            while self._running:
                # Retention expiry must not depend on having a connection: a
                # long outage would otherwise keep sensitive payloads resident.
                self._prune_retained_results()
                try:
                    await self._connect_and_serve()
                except Exception:
                    logger.warning("Connection lost, reconnecting in %.1fs", self._reconnect_delay)
                    self._prune_retained_results()
                    await asyncio.sleep(self._reconnect_delay)
                    self._reconnect_delay = min(self._reconnect_delay * 2, _RECONNECT_MAX)
                    continue
                self._reconnect_delay = _RECONNECT_BASE
                if not self._running:
                    break
                logger.warning("Connection closed, reconnecting immediately")
        except asyncio.CancelledError:
            logger.info("Executor runner cancelled, shutting down")
            raise
        finally:
            logger.info("Executor shutting down, cleaning up resources")
            durable_tool_tasks = tuple(self._durable_tool_tasks.values())
            for task in durable_tool_tasks:
                if not task.cancelling():
                    task.cancel("executor_shutdown")
            if durable_tool_tasks:
                await asyncio.gather(*durable_tool_tasks, return_exceptions=True)
            self._durable_tool_tasks.clear()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._program_runtime.close()
            for pending_program_call in self._pending_program_rpcs.values():
                if not pending_program_call.done():
                    pending_program_call.set_exception(ConnectionError("Executor stopped"))
            self._pending_program_rpcs.clear()
            self._completed_call_results.clear()
            self._retained_result_bytes.clear()
            self._retained_result_expiry.clear()
            replay_tasks = tuple(self._replay_safe_tasks.values())
            for task in replay_tasks:
                task.cancel()
            if replay_tasks:
                await asyncio.gather(*replay_tasks, return_exceptions=True)
            self._replay_safe_tasks.clear()
            self._replay_safe_digests.clear()
            terminal_send_tasks = tuple(self._terminal_send_tasks)
            for task in terminal_send_tasks:
                task.cancel()
            if terminal_send_tasks:
                await asyncio.gather(*terminal_send_tasks, return_exceptions=True)
            self._terminal_send_tasks.clear()
            self._replay_safe_owners.clear()
            self._unary_dedup.cancel_inflight()
            browser_manager = self._runtime_metadata.get("browser_manager")
            if isinstance(browser_manager, BrowserManager):
                self._browser_cleanup_retainer.retain(browser_manager)
            elif browser_manager is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await browser_manager.cleanup()
            await self._browser_cleanup_retainer.wait_until_empty()
            lsp_manager = self._runtime_metadata.get(LSP_MANAGER_KEY)
            if lsp_manager is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await cleanup_lsp_manager(lsp_manager, executor_id=self.config.executor_id)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await cleanup_shell_manager(self._runtime_metadata)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._close_mcp_clients()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._close_oauth_loopback_listeners()
            if self._channel_handler is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._channel_handler.stop_all()
            if self._inference_handler is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._inference_handler.close()
            if self._ollama_runtime_handler is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._ollama_runtime_handler.close()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._resource_collector.aclose()
            watchdog.stop()
            logger.info("Executor shutdown complete")

    async def _connect_and_serve(self) -> None:
        try:
            import websockets
        except ImportError:
            logger.error("websockets package is required for remote executor")
            self._running = False
            return

        url = self.config.controller_url
        if not url or not self.config.controller_token:
            logger.error("controller_url and controller_token are required")
            self._running = False
            return

        # Reconnects are lightweight: an executor process that is already
        # configured keeps its runtime so a flaky link does not force a full
        # reconfigure. The controller decides whether to reconfigure from the
        # config version reported in executor.ready.
        if not self._configured:
            self._runtime_state = "offline"
            self._config_version = 0
            self._tool_handlers = {}
            self._configured_tool_definitions = []

        connect_options: dict[str, Any] = {}
        if urlsplit(url).scheme == "wss":
            # Loading the CA store reads files, so keep it off the loop. Each
            # connection reloads it so a rotated CA bundle applies on reconnect.
            connect_options["ssl"] = await asyncio.to_thread(ssl.create_default_context)

        logger.info("Connecting to controller at %s", url)
        async with websockets.connect(
            url,
            **connect_options,
            compression="deflate",
            max_size=EXECUTOR_WS_MAX_MESSAGE_BYTES,
            ping_interval=_WS_PING_INTERVAL_SECONDS,
            ping_timeout=_WS_PING_TIMEOUT_SECONDS,
        ) as ws:
            self._retired_sender_ids.discard(id(ws))
            self._connection_senders[id(ws)] = _ConnectionSender(ws)
            try:
                logger.info("WebSocket connected, sending executor.ready")
                resource_snapshot = await self._refresh_resource_snapshot(force=True)
                capability_report = await self._current_capability_report()
                ready_id = uuid.uuid4().hex
                await self._send_ws(
                    ws,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "executor.ready",
                            "params": self._build_ready_params(
                                resource_snapshot, capability_report
                            ),
                            "id": ready_id,
                        }
                    ),
                )
                response = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
                if not isinstance(response, dict):
                    raise ValueError("Invalid executor registration response")
                if "error" in response and not isinstance(response["error"], dict):
                    raise ValueError("Invalid executor registration error")
            except BaseException:
                sender = self._connection_senders.pop(id(ws), None)
                if sender is not None:
                    sender.retire()
                self._retired_sender_ids.add(id(ws))
                raise
            if "error" in response:
                logger.error("Registration failed: %s", response["error"].get("message", "unknown"))
                sender = self._connection_senders.pop(id(ws), None)
                if sender is not None:
                    sender.retire()
                self._retired_sender_ids.add(id(ws))
                self._running = False
                return

            # Only our accepted registration ends the previous failure streak.
            # The controller assigns the executor identity from the token; the
            # standalone CLI runs with a placeholder id, so it is not compared.
            registration = response.get("result")
            if (
                isinstance(registration, dict)
                and response.get("id") == ready_id
                and registration.get("status") == "registered"
                and isinstance(registration.get("executor_id"), str)
                and registration["executor_id"]
            ):
                self._current_ws = ws
                self._reconnect_delay = _RECONNECT_BASE
            self._connection_senders[id(ws)].transport.enabled = (
                response.get("result", {}).get("message_transport") == CHUNKED_JSON_PROTOCOL
            )
            logger.info(
                "Registered with controller as %s",
                response.get("result", {}).get("executor_id", "unknown"),
            )

            # Existing adapters can receive messages before the controller
            # reinstalls account callbacks. Retain those notifications until
            # the controller restarts each channel after configuration.
            if self._channel_handler is not None:
                self._channel_handler.pause_notifications()

            async def _background_shell_completed(status: dict[str, Any]) -> None:
                await self._send_ws(
                    ws,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "shell.background_completed",
                            "params": status,
                        }
                    ),
                )

            self._background_shell_completion_callback = _background_shell_completed
            set_background_shell_completion_callback(
                self._runtime_metadata,
                self._background_shell_completion_callback,
            )
            try:
                await notify_pending_background_shell_completions(self._runtime_metadata)
                await self._run_connection_loops(ws)
            finally:
                if self._current_ws is ws:
                    self._current_ws = None
                self._fail_program_rpcs_for_connection(ws)
                sender = self._connection_senders.pop(id(ws), None)
                if sender is not None:
                    sender.retire()
                self._retired_sender_ids.add(id(ws))
                self._background_shell_completion_callback = None
                set_background_shell_completion_callback(self._runtime_metadata, None)
                if self._channel_handler is not None:
                    self._channel_handler.pause_notifications()
                await self._dead_letter_unconfirmed_results()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._close_oauth_loopback_listeners()

    async def _run_connection_loops(self, ws: Any) -> None:
        """Supervise receive and heartbeat loops as one connection lifetime."""

        message_task = asyncio.create_task(
            self._message_loop(ws),
            name=f"executor-message-loop-{self.config.executor_id}",
        )
        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(ws),
            name=f"executor-heartbeat-{self.config.executor_id}",
        )
        tasks = {message_task, heartbeat_task}
        try:
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            heartbeat_error = (
                heartbeat_task.exception()
                if heartbeat_task in done and not heartbeat_task.cancelled()
                else None
            )
            if heartbeat_error is not None:
                metadata = _websocket_close_metadata(ws, heartbeat_error)
                logger.warning(
                    "Executor heartbeat failed; closing controller connection: %s: %s",
                    type(heartbeat_error).__name__,
                    _safe_base_exception_message(heartbeat_error),
                    extra={
                        "extra_data": {
                            "executor_id": self.config.executor_id,
                            "error_type": type(heartbeat_error).__name__,
                            **metadata,
                        }
                    },
                )
                with contextlib.suppress(Exception):
                    await ws.close(code=1011, reason="executor heartbeat failure")
                raise heartbeat_error
            if message_task in done:
                message_error = message_task.exception()
                if message_error is not None:
                    raise message_error
                logger.info(
                    "Controller connection closed",
                    extra={
                        "extra_data": {
                            "executor_id": self.config.executor_id,
                            **_websocket_close_metadata(ws),
                        }
                    },
                )
                return

            if heartbeat_error is None and not self._running:
                with contextlib.suppress(Exception):
                    await ws.close(code=1000, reason="executor shutdown")
                return
            if heartbeat_error is None:
                heartbeat_error = RuntimeError("executor heartbeat stopped unexpectedly")
            metadata = _websocket_close_metadata(ws, heartbeat_error)
            logger.warning(
                "Executor heartbeat failed; closing controller connection: %s: %s",
                type(heartbeat_error).__name__,
                _safe_base_exception_message(heartbeat_error),
                extra={
                    "extra_data": {
                        "executor_id": self.config.executor_id,
                        "error_type": type(heartbeat_error).__name__,
                        **metadata,
                    }
                },
            )
            with contextlib.suppress(Exception):
                await ws.close(code=1011, reason="executor heartbeat failure")
            raise heartbeat_error
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._cancel_connection_handler_tasks()

    async def _message_loop(self, ws: Any) -> None:
        receiver = JSONMessageReceiver()
        sender = self._connection_senders.get(id(ws))
        receiver.enabled = sender is not None and sender.transport.enabled
        try:
            await self._receive_messages(ws, receiver)
        finally:
            await receiver.close()

    async def _receive_messages(self, ws: Any, receiver: JSONMessageReceiver) -> None:
        logger.info("Entering message loop, waiting for controller commands")
        async for raw_message in self._transport_messages(ws, receiver):
            try:
                msg = json.loads(raw_message)
            except json.JSONDecodeError:
                continue

            msg = await receiver.feed(msg)
            if msg is None:
                continue

            method = msg.get("method")
            msg_id = msg.get("id")
            params = msg.get("params", {})
            if (
                not isinstance(method, str)
                and isinstance(msg_id, str)
                and msg_id in self._pending_program_rpcs
                and ("result" in msg or "error" in msg)
            ):
                program_future = self._pending_program_rpcs.pop(msg_id)
                if not program_future.done():
                    if "error" in msg:
                        error = msg.get("error")
                        program_future.set_exception(
                            RuntimeError(
                                str(error.get("message", "Program tool call failed"))
                                if isinstance(error, dict)
                                else "Program tool call failed"
                            )
                        )
                    else:
                        result = msg.get("result")
                        program_future.set_result(result if isinstance(result, dict) else {})
                        del result
                # A nested program result can be tens of MiB. The waiting program
                # owns it now; this loop must not pin it until the next frame.
                del msg, program_future
                continue
            replay_owner = False
            replay_call_id = ""
            if (
                method
                in {
                    "tool.list",
                    "tool.result_fetch",
                    "lsp.status",
                    "shell.background_status",
                    "local_model.status",
                    "local_model.show",
                    "llm.discover_models",
                    "llm.discover_voices",
                    "executor.mcp.reload_credentials",
                }
                and isinstance(params, dict)
                and params.get("_cognis_replay_safe_unary") is True
            ):
                call_id = str(params.get("_cognis_unary_call_id") or "")
                claimed_digest = str(params.get("_cognis_unary_payload_digest") or "")
                clean_params = {
                    key: value
                    for key, value in params.items()
                    if not key.startswith("_cognis_unary_") and key != "_cognis_replay_safe_unary"
                }
                digest = UnaryDedupCache.digest({"method": method, "params": clean_params})
                if not call_id or digest != claimed_digest:
                    await self._send_rpc_error(ws, msg_id, -32602, "Invalid unary dedup metadata")
                    continue
                params = clean_params
                try:
                    future, owner = self._unary_dedup.join_or_claim(call_id, digest)
                except UnaryCallConflict:
                    self._create_background_handler_task(
                        self._send_rpc_error(ws, msg_id, -32061, "Unary call ID payload conflict"),
                        "unary.conflict",
                        msg_id=msg_id,
                    )
                    continue
                replay_owner = owner
                replay_call_id = call_id
                if not owner:
                    assert future is not None
                    self._create_background_handler_task(
                        self._replay_unary_future(ws, msg_id, future),
                        "unary.replay",
                        msg_id=msg_id,
                    )
                    continue
                if msg_id is not None:
                    self._unary_dedup_requests[str(msg_id)] = (call_id, digest)
            if method in _LOCAL_INFERENCE_START_METHODS and not self._local_inference_enabled:
                await self._send_rpc_error(
                    ws,
                    msg_id,
                    -32045,
                    "Local inference is disabled on this executor",
                )
                continue

            if method == "executor.configure":
                await self._handle_configure(ws, msg_id, params)
            elif method == "executor.mcp.reload_credentials":
                creator = (
                    self._create_replay_safe_handler_task
                    if replay_owner
                    else self._create_background_handler_task
                )
                creator(
                    self._handle_mcp_credential_reload(ws, msg_id, params),
                    method,
                    **({"call_id": replay_call_id} if replay_owner else {}),
                    **({"owner_ws": ws} if replay_owner else {}),
                    msg_id=msg_id,
                )
            elif method == "executor.mcp.retry":
                self._create_background_handler_task(
                    self._handle_mcp_retry(ws, msg_id, params), method, msg_id=msg_id
                )
            elif method == "tool.list":
                logger.debug("Received tool.list request")
                if replay_owner:
                    self._create_replay_safe_handler_task(
                        self._handle_tool_list(ws, msg_id),
                        "tool.list",
                        call_id=replay_call_id,
                        msg_id=msg_id,
                        owner_ws=ws,
                    )
                else:
                    await self._handle_tool_list(ws, msg_id)
            elif method == "skill.assets.prepare":
                self._create_background_handler_task(
                    self._handle_skill_assets_prepare(ws, msg_id, params),
                    method,
                    msg_id=msg_id,
                )
            elif method == "fs.digest":
                creator = (
                    self._create_replay_safe_handler_task
                    if replay_owner
                    else self._create_background_handler_task
                )
                creator(
                    self._handle_file_digest(ws, msg_id, params),
                    method,
                    **({"call_id": replay_call_id} if replay_owner else {}),
                    **({"owner_ws": ws} if replay_owner else {}),
                    msg_id=msg_id,
                )
            elif method == "tool.result_fetch":
                if replay_owner:
                    self._create_replay_safe_handler_task(
                        self._handle_tool_result_fetch(ws, msg_id, params),
                        "tool.result_fetch",
                        call_id=replay_call_id,
                        msg_id=msg_id,
                        owner_ws=ws,
                    )
                else:
                    await self._handle_tool_result_fetch(ws, msg_id, params)
            elif method == "tool.execute":
                tool_name = params.get("tool_name", params.get("name", "?"))
                logger.debug("Received tool.execute: %s", tool_name)
                call_id = str(params.get("call_id", msg_id or "unknown"))
                params["call_id"] = call_id
                if self._call_journal is not None:
                    try:
                        admitted = await self._call_journal.accept(
                            params, self.executor_instance_id
                        )
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        reason = (
                            "sqlite"
                            if isinstance(exc, sqlite3.Error)
                            else "filesystem"
                            if isinstance(exc, OSError)
                            else "identity_conflict"
                        )
                        storage_error_code = getattr(exc, "sqlite_errorcode", None) or getattr(
                            exc, "errno", None
                        )
                        logger.warning(
                            "Executor receipt admission rejected call_id=%s operation=accept reason=%s "
                            "error_type=%s storage_error_code=%s",
                            call_id,
                            reason,
                            type(exc).__name__,
                            storage_error_code,
                        )
                        detail = (
                            "Receipt journal storage is unavailable; check executor logs, "
                            "disk space and permissions."
                            if reason in {"sqlite", "filesystem"}
                            else "The call ID conflicts with an existing execution receipt."
                        )
                        await self._send_rpc_result(
                            ws,
                            msg_id,
                            {
                                "call_id": call_id,
                                "is_error": True,
                                "output": "Executor receipt admission failed; tool was not executed. "
                                + detail,
                                "metadata": {
                                    "code": "executor_receipt_admission_failed",
                                    "delivery_state": "not_sent",
                                    "error_type": type(exc).__name__,
                                    "reason": reason,
                                    "storage_error_code": storage_error_code,
                                },
                            },
                        )
                        continue
                    if not admitted:
                        report = await self._receipt_report(call_id)
                        if report is not None and report.get("state") == "terminal":
                            await self._send_rpc_result(ws, msg_id, report["result"])
                        else:
                            logger.warning(
                                "Executor receipt unresolved call_id=%s operation=fetch state=%s",
                                call_id,
                                report.get("state") if report is not None else "missing",
                            )
                            await self._send_rpc_error(
                                ws,
                                msg_id,
                                -32000,
                                "Tool call already accepted; reconcile its outcome before retrying.",
                            )
                        continue
                original_call_id = self._same_turn_tool_call_deduplicator.original_call_id(params)
                if original_call_id is not None:
                    logger.warning(
                        "Rejected duplicate same-turn tool call",
                        extra={
                            "extra_data": {
                                "executor_id": self.config.executor_id,
                                "call_id": call_id,
                                "original_call_id": original_call_id,
                                "tool_name": tool_name,
                                "reason": "duplicate_tool_call_same_turn",
                            }
                        },
                    )
                    await self._send_tool_execution_result(
                        ws,
                        msg_id,
                        params,
                        {
                            "call_id": call_id,
                            "output": json.dumps(
                                {
                                    "status": "rejected",
                                    "reason": "duplicate_tool_call_same_turn",
                                    "original_call_id": original_call_id,
                                },
                                separators=(",", ":"),
                            ),
                            "is_error": True,
                            "duration_ms": 0,
                        },
                    )
                    continue
                call_id = str(params.get("call_id") or msg_id or uuid.uuid4().hex)
                params["call_id"] = call_id
                request_runtime_metadata = params.get("runtime_metadata")
                self._register_call(
                    call_id,
                    str(params.get("tool_name") or ""),
                    turn_id=(
                        request_runtime_metadata.get("turn_id")
                        if isinstance(request_runtime_metadata, dict)
                        else None
                    ),
                )
                task = self._create_durable_tool_task(
                    self._handle_deduplicated_tool_execute(ws, msg_id, params),
                    call_id=call_id,
                    msg_id=msg_id,
                )
                self._active_calls[params.get("call_id", msg_id)] = task
            elif method == "program.status":
                updated = self._program_runtime.update_status(params)
                if not updated:
                    logger.debug(
                        "Ignored stale program status",
                        extra={"extra_data": {"executor_id": self.config.executor_id}},
                    )
                else:
                    for waiter in tuple(self._program_rpc_waiters.values()):
                        waiter.update_status(params)
            elif method == "tool.cancel":
                call_id = params.get("call_id")
                logger.debug("Received tool.cancel: %s", call_id)
                cancelled = False
                if call_id and call_id in self._active_calls:
                    self._active_calls[call_id].cancel()
                    cancelled = True
                if msg_id is not None:
                    await self._send_rpc_result(
                        ws,
                        msg_id,
                        {"call_id": call_id, "cancelled": cancelled},
                    )
            elif method == "tool.result_ack":
                acknowledged = False
                if self._call_journal is not None:
                    acknowledged = await self._call_journal.acknowledge(
                        str(params.get("call_id") or ""),
                        scope=params.get("scope"),
                        require_scope=True,
                    )
                if acknowledged:
                    # The controller recorded the result, so it was delivered.
                    tracked = self._unconfirmed_results.pop(str(params["call_id"]), None)
                    if tracked is not None:
                        self._unconfirmed_bytes -= tracked[1]
                await self._send_rpc_result(ws, msg_id, {"acknowledged": acknowledged})
            elif method == "tool.background":
                call_id = params.get("call_id")
                control = (
                    self._background_controls.get(str(call_id)) if call_id is not None else None
                )
                outcome = (
                    control.request()
                    if control is not None
                    else ToolBackgroundRequestOutcome.UNKNOWN_CALL
                )
                logger.debug("Received tool.background: %s -> %s", call_id, outcome.value)
                if msg_id is not None:
                    await self._send_rpc_result(
                        ws,
                        msg_id,
                        {
                            "call_id": call_id,
                            "accepted": outcome is ToolBackgroundRequestOutcome.ACCEPTED,
                            "outcome": outcome.value,
                        },
                    )
            elif method == "browser.session_terminal":
                self._create_background_handler_task(
                    self._handle_browser_session_terminal(ws, msg_id, params),
                    method,
                    msg_id=msg_id,
                )
            elif method == "llm.complete":
                logger.debug("Received llm.complete")
                request_id = str(params.get("request_id") or msg_id or "")
                inference_key = f"llm:{request_id}"
                task = self._create_background_handler_task(
                    self._handle_llm_complete(ws, msg_id, params), "llm.complete", msg_id=msg_id
                )
                self._active_calls[inference_key] = task

                def _remove_active_inference(
                    finished: asyncio.Future[Any],
                    key: str = inference_key,
                ) -> None:
                    if self._active_calls.get(key) is finished:
                        self._active_calls.pop(key, None)

                task.add_done_callback(_remove_active_inference)
            elif method == "llm.speech_input":
                try:
                    self._speech_streams.feed(
                        str(params["request_id"]),
                        str(params.get("audio_base64", "")),
                        params.get("final") is True,
                    )
                    await self._send_rpc_result(ws, msg_id, {"accepted": True})
                except (ValueError, asyncio.QueueFull):
                    await self._send_rpc_error(ws, msg_id, -32602, "Invalid speech input")
            elif method == "llm.cancel":
                self._create_background_handler_task(
                    self._handle_llm_cancel(ws, msg_id, params),
                    method,
                    msg_id=msg_id,
                )
            elif method == "llm.discover_voices":
                creator = (
                    self._create_replay_safe_handler_task
                    if replay_owner
                    else self._create_background_handler_task
                )
                creator(
                    self._handle_llm_discover_voices(ws, msg_id, params),
                    "llm.discover_voices",
                    **({"call_id": replay_call_id} if replay_owner else {}),
                    **({"owner_ws": ws} if replay_owner else {}),
                    msg_id=msg_id,
                )
            elif method == "llm.discover_models":
                logger.debug("Received llm.discover_models")
                creator = (
                    self._create_replay_safe_handler_task
                    if replay_owner
                    else self._create_background_handler_task
                )
                creator(
                    self._handle_llm_discover_models(ws, msg_id, params),
                    "llm.discover_models",
                    **({"call_id": replay_call_id} if replay_owner else {}),
                    **({"owner_ws": ws} if replay_owner else {}),
                    msg_id=msg_id,
                )
            elif method == "local_model.status":
                creator = (
                    self._create_replay_safe_handler_task
                    if replay_owner
                    else self._create_background_handler_task
                )
                creator(
                    self._handle_local_model_status(ws, msg_id),
                    "local_model.status",
                    **({"call_id": replay_call_id} if replay_owner else {}),
                    **({"owner_ws": ws} if replay_owner else {}),
                    msg_id=msg_id,
                )
            elif method == "local_model.show":
                creator = (
                    self._create_replay_safe_handler_task
                    if replay_owner
                    else self._create_background_handler_task
                )
                creator(
                    self._handle_local_model_show(ws, msg_id, params),
                    "local_model.show",
                    **({"call_id": replay_call_id} if replay_owner else {}),
                    **({"owner_ws": ws} if replay_owner else {}),
                    msg_id=msg_id,
                )
            elif method == "local_model.operation.start":
                self._create_background_handler_task(
                    self._handle_local_model_operation_start(ws, msg_id, params),
                    "local_model.operation.start",
                    msg_id=msg_id,
                )
            elif method == "local_model.operation.status":
                self._create_background_handler_task(
                    self._handle_local_model_operation_status(ws, msg_id, params),
                    "local_model.operation.status",
                    msg_id=msg_id,
                )
            elif method == "local_model.operation.cancel":
                self._create_background_handler_task(
                    self._handle_local_model_operation_cancel(ws, msg_id, params),
                    "local_model.operation.cancel",
                    msg_id=msg_id,
                )
            elif method == "llm.video":
                self._create_background_handler_task(
                    self._handle_video(ws, msg_id, params),
                    "llm.video",
                    msg_id=msg_id,
                )
            elif method == "llm.image_generate":
                logger.debug("Received llm.image_generate")
                self._create_background_handler_task(
                    self._handle_llm_image_generate(ws, msg_id, params),
                    "llm.image_generate",
                    msg_id=msg_id,
                )
            elif method == "llm.transcribe":
                logger.debug("Received llm.transcribe")
                self._create_background_handler_task(
                    self._handle_llm_transcribe(ws, msg_id, params),
                    "llm.transcribe",
                    msg_id=msg_id,
                )
            elif method == "llm.synthesize":
                logger.debug("Received llm.synthesize")
                self._create_background_handler_task(
                    self._handle_llm_synthesize(ws, msg_id, params),
                    "llm.synthesize",
                    msg_id=msg_id,
                )
            elif method == "channel.start":
                logger.info("Received channel.start for account %s", params.get("account_id", "?"))
                self._create_background_handler_task(
                    self._handle_channel_start(ws, msg_id, params),
                    "channel.start",
                    msg_id=msg_id,
                )
            elif method == "channel.stop":
                logger.info("Received channel.stop for account %s", params.get("account_id", "?"))
                self._create_background_handler_task(
                    self._handle_channel_stop(ws, msg_id, params), "channel.stop", msg_id=msg_id
                )
            elif method == "channel.send":
                logger.debug("Received channel.send for account %s", params.get("account_id", "?"))
                self._create_background_handler_task(
                    self._handle_channel_send(ws, msg_id, params), "channel.send", msg_id=msg_id
                )
            elif method == "channel.resolve_recipient":
                self._create_background_handler_task(
                    self._handle_channel_resolve_recipient(ws, msg_id, params),
                    "channel.resolve_recipient",
                    msg_id=msg_id,
                )
            elif method == "channel.fetch_media":
                self._create_background_handler_task(
                    self._handle_channel_fetch_media(ws, msg_id, params),
                    "channel.fetch_media",
                    msg_id=msg_id,
                )
            elif method == "channel.typing":
                self._create_background_handler_task(
                    self._handle_channel_typing(ws, msg_id, params),
                    "channel.typing",
                    msg_id=msg_id,
                )
            elif method == "channel.mark_read":
                self._create_background_handler_task(
                    self._handle_channel_mark_read(ws, msg_id, params),
                    "channel.mark_read",
                    msg_id=msg_id,
                )
            elif method == "channel.sync_profile":
                self._create_background_handler_task(
                    self._handle_channel_sync_profile(ws, msg_id, params),
                    "channel.sync_profile",
                    msg_id=msg_id,
                )
            elif method == "lsp.status":
                creator = (
                    self._create_replay_safe_handler_task
                    if replay_owner
                    else self._create_background_handler_task
                )
                creator(
                    self._handle_lsp_status(ws, msg_id, params),
                    "lsp.status",
                    **({"call_id": replay_call_id} if replay_owner else {}),
                    **({"owner_ws": ws} if replay_owner else {}),
                    msg_id=msg_id,
                )
            elif method == "shell.background_status":
                creator = (
                    self._create_replay_safe_handler_task
                    if replay_owner
                    else self._create_background_handler_task
                )
                creator(
                    self._handle_background_shell_status(ws, msg_id, params),
                    "shell.background_status",
                    **({"call_id": replay_call_id} if replay_owner else {}),
                    **({"owner_ws": ws} if replay_owner else {}),
                    msg_id=msg_id,
                )
            elif method == "shell.background_stop":
                self._create_background_handler_task(
                    self._handle_background_shell_stop(ws, msg_id, params),
                    "shell.background_stop",
                    msg_id=msg_id,
                )
            elif method == "oauth.loopback_start":
                self._create_background_handler_task(
                    self._handle_oauth_loopback_start(ws, msg_id, params),
                    "oauth.loopback_start",
                    msg_id=msg_id,
                )
            elif method == "oauth.loopback_stop":
                self._create_background_handler_task(
                    self._handle_oauth_loopback_stop(ws, msg_id, params),
                    "oauth.loopback_stop",
                    msg_id=msg_id,
                )
            elif method == "executor.cancel":
                logger.info("Received executor.cancel, shutting down")
                if msg_id is not None:
                    await self._send_rpc_result(ws, msg_id, {"status": "shutting_down"})
                self._running = False
                break
            else:
                # Reply so a newer controller fails fast against an older
                # executor instead of waiting for its RPC timeout.
                if not isinstance(method, str) or not method:
                    logger.debug("Received frame without RPC method")
                    continue
                logger.warning(
                    "Received unsupported RPC method",
                    extra={"extra_data": {"method": method, "msg_id": msg_id}},
                )
                await self._send_rpc_error(
                    ws,
                    msg_id,
                    -32601,
                    f"Method not found: {method}",
                    data={"method": method},
                )
        if self._running:
            logger.warning("Controller websocket closed, leaving message loop")
        else:
            logger.info("Executor message loop stopped")
        # Let background unary handlers publish their terminal result and let
        # reconnect joiners consume it before a finite test/fake websocket
        # returns. A real connection teardown still cancels handlers in the
        # connection-loop supervisor.
        await asyncio.sleep(0)

    def _create_background_handler_task(
        self,
        coro: Any,
        method: str,
        *,
        msg_id: str | None,
    ) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._connection_handler_tasks.add(task)

        def _consume_result(done: asyncio.Task[Any]) -> None:
            self._connection_handler_tasks.discard(done)
            try:
                done.result()
            except asyncio.CancelledError:
                logger.debug(
                    "Background handler task cancelled",
                    extra={"extra_data": {"method": method, "msg_id": msg_id}},
                )
            except ConnectionClosed:
                logger.debug(
                    "Background handler task could not reply because websocket closed",
                    extra={"extra_data": {"method": method, "msg_id": msg_id}},
                )
            except Exception:
                logger.exception(
                    "Background handler task failed",
                    extra={"extra_data": {"method": method, "msg_id": msg_id}},
                )

        task.add_done_callback(_consume_result)
        return task

    def _create_durable_tool_task(
        self,
        coro: Any,
        *,
        call_id: str,
        msg_id: str | None,
    ) -> asyncio.Task[Any]:
        """Run a tool execution independently of one websocket lifetime.

        Tool work must survive transport loss: the controller can reconnect and
        fetch the retained result instead of treating a network blip as an
        unknown outcome. Cancellation still comes from ``tool.cancel``, the
        tool's own timeout, or executor shutdown.
        """

        task = asyncio.create_task(coro, name=f"executor-tool-{call_id}")
        self._durable_tool_tasks[call_id] = task

        def _consume_result(done: asyncio.Task[Any]) -> None:
            if self._durable_tool_tasks.get(call_id) is done:
                self._durable_tool_tasks.pop(call_id, None)
            # A task cancelled before its body ran never reaches the handler's
            # own cleanup, so settle here to avoid a permanently "running" call.
            if call_id in self._call_records:
                self._settle_call(call_id, "cancelled" if done.cancelled() else "failed")
            if self._active_calls.get(call_id) is done:
                self._active_calls.pop(call_id, None)
            try:
                done.result()
            except asyncio.CancelledError:
                logger.debug(
                    "Durable tool task cancelled",
                    extra={"extra_data": {"call_id": call_id, "msg_id": msg_id}},
                )
            except ConnectionClosed:
                logger.debug(
                    "Durable tool task could not reply because websocket closed",
                    extra={"extra_data": {"call_id": call_id, "msg_id": msg_id}},
                )
            except Exception:
                logger.exception(
                    "Durable tool task failed",
                    extra={"extra_data": {"call_id": call_id, "msg_id": msg_id}},
                )

        task.add_done_callback(_consume_result)
        return task

    async def _handle_tool_result_fetch(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        """Report the current outcome of a previously accepted tool call."""

        call_id = str(params.get("call_id") or "")
        if not call_id:
            await self._send_rpc_error(ws, msg_id, -32602, "tool.result_fetch requires call_id")
            return None
        payload: dict[str, Any] = {
            "call_id": call_id,
            "executor_instance_id": self.executor_instance_id,
        }
        report = await self._receipt_report(call_id, scope=params.get("scope"), require_scope=True)
        if report is not None:
            await self._send_rpc_result(ws, msg_id, report)
            return
        self._prune_retained_results()
        retained = self._completed_call_results.get(call_id)
        if retained is not None:
            payload["state"] = "terminal"
            payload["result"] = dict(retained)
        elif call_id in self._call_records or call_id in self._durable_tool_tasks:
            payload["state"] = "active"
        elif call_id in self._accepted_call_ids:
            # The call definitely reached this process but its result is no
            # longer retained. The outcome is unrecoverable, never "never ran".
            payload["state"] = "terminal_result_unavailable"
        elif self._accepted_call_ids_overflowed:
            # History was truncated, so absence proves nothing.
            payload["state"] = "indeterminate"
        else:
            payload["state"] = "unknown"
        await self._send_rpc_result(ws, msg_id, payload)

    async def _receipt_report(
        self,
        call_id: str,
        *,
        scope: dict[str, Any] | None = None,
        require_scope: bool = False,
    ) -> dict[str, Any] | None:
        """Combine the journal's acceptance evidence with this process's memory."""
        if self._call_journal is None:
            return None
        report = await self._call_journal.fetch(
            call_id, self.executor_instance_id, scope=scope, require_scope=require_scope
        )
        if report is None or report["state"] == "terminal":
            return report
        if call_id in self._durable_tool_tasks:
            report["state"] = "active"
        elif report.get("accepted_executor_instance_id") == self.executor_instance_id:
            # This process ran the call and keeps delivered results in memory
            # only; the scope already matched.
            self._prune_retained_results()
            retained = self._completed_call_results.get(call_id)
            if retained is not None:
                report.update(state="terminal", result=dict(retained), durable_receipt=False)
            elif call_id in self._call_records:
                report["state"] = "active"
            elif call_id in self._accepted_call_ids:
                report["state"] = "terminal_result_unavailable"
        return report

    async def _dead_letter(
        self, call_id: str, result: dict[str, Any], params: dict[str, Any] | None = None
    ) -> None:
        """Keep a result whose delivery may have failed until the controller fetches it."""
        if self._call_journal is None:
            return
        # complete() logs the failure; the result stays in memory for this process.
        with contextlib.suppress(OSError, ValueError, sqlite3.Error):
            await self._call_journal.complete(
                call_id, result, params=params, instance_id=self.executor_instance_id
            )

    async def _deliver_result(
        self,
        ws: Any,
        msg_id: str | None,
        call_id: str,
        result: dict[str, Any],
        params: dict[str, Any],
    ) -> None:
        """Send a tool result; keep it as a dead letter when delivery may fail.

        A dead connection goes unnoticed for up to the ping interval plus its
        timeout, and frames sent meanwhile are lost, so results sent within
        that window are remembered until the connection closes.
        """
        try:
            size = await self._send_rpc_result(ws, msg_id, result)
        except BaseException:
            # Also on cancellation, e.g. shutdown during a stalled send.
            await asyncio.shield(self._dead_letter(call_id, result, params))
            raise
        previous = self._unconfirmed_results.pop(call_id, None)
        if previous is not None:
            self._unconfirmed_bytes -= previous[1]
        # Nothing was sent without a message ID, and the store would refuse a
        # result above its limit (checked on the sent frame, slightly larger
        # than the stored form). Only admitted calls get here, and an
        # acknowledgement removes the entry, so it needs no request identity.
        if 0 < size <= MAX_STORED_RESULT_BYTES:
            self._unconfirmed_results[call_id] = (monotonic(), size, result)
            self._unconfirmed_bytes += size
        self._prune_unconfirmed_results()

    def _prune_unconfirmed_results(self) -> None:
        cutoff = monotonic() - _WS_PING_INTERVAL_SECONDS - _WS_PING_TIMEOUT_SECONDS
        while self._unconfirmed_results:
            call_id, (sent_at, size, _result) = next(iter(self._unconfirmed_results.items()))
            if sent_at >= cutoff and self._unconfirmed_bytes <= _MAX_UNCONFIRMED_RESULT_BYTES:
                return
            del self._unconfirmed_results[call_id]
            self._unconfirmed_bytes -= size

    async def _dead_letter_unconfirmed_results(self) -> None:
        """Store the results sent within the keepalive window before a close."""
        self._prune_unconfirmed_results()
        unconfirmed, self._unconfirmed_results = self._unconfirmed_results, {}
        self._unconfirmed_bytes = 0
        for call_id, (_sent_at, _size, result) in unconfirmed.items():
            await self._dead_letter(call_id, result)

    def _create_replay_safe_handler_task(
        self,
        coro: Any,
        method: str,
        *,
        call_id: str,
        msg_id: str | None,
        owner_ws: Any,
    ) -> asyncio.Task[Any]:
        """Run a replay-safe unary owner independently of one websocket."""

        task = asyncio.create_task(coro)
        self._replay_safe_tasks[call_id] = task
        self._replay_safe_owners[call_id] = (owner_ws, msg_id)
        dedup = self._unary_dedup_requests.get(str(msg_id))
        if dedup is not None:
            self._replay_safe_digests[call_id] = dedup[1]

        def _consume_result(done: asyncio.Task[Any]) -> None:
            if self._replay_safe_tasks.get(call_id) is done:
                self._replay_safe_tasks.pop(call_id, None)
            digest = self._replay_safe_digests.pop(call_id, None)
            if done.cancelled() or done.exception() is not None:
                for request_id, dedup in tuple(self._unary_dedup_requests.items()):
                    if dedup[0] == call_id:
                        self._unary_dedup_requests.pop(request_id, None)
                if digest is not None:
                    frame = self._unary_dedup.complete_error(
                        call_id,
                        digest,
                        message=(
                            "Replay-safe unary call was cancelled"
                            if done.cancelled()
                            else "Replay-safe unary call failed before completion"
                        ),
                    )
                    self._schedule_terminal_send(call_id, frame)
            self._replay_safe_owners.pop(call_id, None)
            try:
                done.result()
            except asyncio.CancelledError:
                logger.debug(
                    "Replay-safe unary task cancelled",
                    extra={"extra_data": {"method": method, "msg_id": msg_id}},
                )
            except Exception:
                logger.exception(
                    "Replay-safe unary task failed",
                    extra={"extra_data": {"method": method, "msg_id": msg_id}},
                )

        task.add_done_callback(_consume_result)
        while len(self._replay_safe_tasks) > self._unary_dedup.max_entries:
            evicted_id, evicted = next(iter(self._replay_safe_tasks.items()))
            self._replay_safe_tasks.pop(evicted_id, None)
            if not evicted.done():
                evicted.cancel()
            digest = self._replay_safe_digests.get(evicted_id)
            if digest is not None:
                frame = self._unary_dedup.evict(evicted_id, digest)
                self._schedule_terminal_send(evicted_id, frame)
                self._replay_safe_owners.pop(evicted_id, None)
        return task

    def _schedule_terminal_send(self, call_id: str, frame: dict[str, Any]) -> None:
        owner = self._replay_safe_owners.get(call_id)
        if owner is None:
            return None
        ws, msg_id = owner
        task = asyncio.create_task(self._send_terminal_frame(ws, msg_id, frame))
        self._terminal_send_tasks.add(task)
        task.add_done_callback(self._terminal_send_tasks.discard)

    async def _send_terminal_frame(
        self, ws: Any, msg_id: str | None, frame: dict[str, Any]
    ) -> None:
        if msg_id is None:
            return None
        outbound = dict(frame)
        outbound["id"] = msg_id
        try:
            await asyncio.wait_for(
                self._send_ws(ws, json.dumps(outbound, separators=(",", ":"))),
                timeout=5.0,
            )
        except (asyncio.CancelledError, Exception):
            return None

    async def _cancel_connection_handler_tasks(self) -> None:
        """Cancel and drain RPC handlers owned by the closing connection."""

        tasks = tuple(self._connection_handler_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._connection_handler_tasks.difference_update(tasks)
        for call_id, task in tuple(self._active_calls.items()):
            if task in tasks or task.done():
                self._active_calls.pop(call_id, None)

    async def _handle_configure(self, ws: Any, msg_id: str | None, params: dict[str, Any]) -> None:
        async with self._runtime_config_lock:
            await self._notify_tools_changed(ws)
            # tool.list responses cannot opt into caching while this lock is
            # held, so a pre-change invalidation also covers failed rollbacks.
            await self._handle_configure_unlocked(ws, msg_id, params)

    async def _handle_configure_unlocked(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        requested_version = int(params.get("config_version") or (self._config_version + 1))
        mcp_servers_raw = params.get("mcp_servers") or []
        logger.info(
            "Received executor.configure v%d (current v%d, %d MCP server(s))",
            requested_version,
            self._config_version,
            len(mcp_servers_raw),
        )
        # Re-applying the current version must stay possible: a reconnecting
        # runner keeps its config, and the controller may not have persisted the
        # applied version before the socket dropped. Only an older version is
        # stale, otherwise that mismatch would deadlock configuration.
        if requested_version < self._config_version:
            logger.warning(
                "Ignoring stale executor.configure v%d (already at v%d)",
                requested_version,
                self._config_version,
            )
            await self._send_rpc_error(ws, msg_id, -32020, "Stale executor.configure version")
            return None

        previous_configured = self._configured
        previous_runtime_state = self._runtime_state
        self._runtime_state = "reconfiguring"

        config = params.get("config", {})
        enabled_tools = params.get("enabled_tools", [])
        enabled_tool_groups = params.get("enabled_tool_groups", [])
        secrets = dict(params.get("secrets") or {})

        previous_clients = self._mcp_clients
        previous_tool_handlers = dict(self._tool_handlers)
        previous_tool_definitions = list(self._configured_tool_definitions)
        previous_runtime_metadata = dict(self._runtime_metadata)
        previous_capability_report = self._capability_report
        previous_mcp_credential_revisions = dict(self._mcp_credential_revisions)
        previous_lsp_manager = previous_runtime_metadata.get(LSP_MANAGER_KEY)
        previous_shell_manager = previous_runtime_metadata.get(SHELL_MANAGER_KEY)
        previous_ollama_handler = self._ollama_runtime_handler
        previous_local_inference_enabled = self._local_inference_enabled
        previous_ollama_config = (
            previous_ollama_handler.config if previous_ollama_handler is not None else None
        )

        try:
            inference_config = resolve_executor_local_inference_config(
                config if isinstance(config, dict) else {}
            )
            ollama_config = inference_config.ollama_runtime.model_copy(
                update={"management_enabled": inference_config.ollama_management_enabled}
            )
            mcp_servers = [MCPServerConfig.model_validate(item) for item in mcp_servers_raw]
            if not component_available("mcp"):
                staged_mcp_clients: dict[str, MCPClient] = {}
                discovered_tools: list[ToolDefinition] = []
                mcp_statuses: list[dict[str, Any]] = []
                mcp_warnings: list[str] = (
                    ["MCP component is unavailable; install cognis-executor[mcp]."]
                    if mcp_servers
                    else []
                )
            else:
                validate_unique_server_names(mcp_servers)
                async with asyncio.timeout(_MCP_PREPARE_TOTAL_TIMEOUT_SECONDS):
                    (
                        staged_mcp_clients,
                        discovered_tools,
                        mcp_statuses,
                        mcp_warnings,
                    ) = await self._prepare_mcp_runtime(mcp_servers, secrets)
        except Exception as exc:
            logger.warning(
                "Configure v%d failed during MCP preparation: %s", requested_version, exc
            )
            self._mcp_clients = previous_clients
            self._tool_handlers = previous_tool_handlers
            self._configured_tool_definitions = previous_tool_definitions
            self._runtime_metadata = previous_runtime_metadata
            self._capability_report = previous_capability_report
            self._mcp_credential_revisions = previous_mcp_credential_revisions
            self._local_inference_enabled = previous_local_inference_enabled
            self._configured = previous_configured
            self._runtime_state = "blocked" if not previous_configured else previous_runtime_state
            await self._send_rpc_error(ws, msg_id, -32021, f"Executor configure failed: {exc}")
            return None
        except BaseException as exc:
            if _should_reraise_isolated_exception(exc):
                raise
            message = _safe_base_exception_message(exc)
            logger.warning(
                "Configure v%d failed during isolated MCP preparation error: %s",
                requested_version,
                message,
                exc_info=True,
            )
            self._mcp_clients = previous_clients
            self._tool_handlers = previous_tool_handlers
            self._configured_tool_definitions = previous_tool_definitions
            self._runtime_metadata = previous_runtime_metadata
            self._capability_report = previous_capability_report
            self._mcp_credential_revisions = previous_mcp_credential_revisions
            self._local_inference_enabled = previous_local_inference_enabled
            self._configured = previous_configured
            self._runtime_state = "blocked" if not previous_configured else previous_runtime_state
            await self._send_rpc_error(
                ws,
                msg_id,
                -32021,
                f"Executor configure failed during MCP preparation: {message}",
            )
            return None

        native_defs = filter_tools_by_executor(
            executor_tool_definitions(),
            enabled_tools,
            enabled_tool_groups,
        )

        # Generate dynamic web tool definitions from controller-provided config
        web_config_raw = params.get("web_config") or {}
        web_backends = web_config_raw.get("web_available_backends", ["direct"])
        browser_config = config.get("browser") if isinstance(config, dict) else {}
        web_modules = load_component("web")
        if web_modules:
            web_defs = web_modules[0].web_tool_definitions(
                web_backends,
                default_backend=web_config_raw.get("web_backend"),
                available_search_backends=web_config_raw.get("web_available_search_backends"),
                available_fetch_backends=web_config_raw.get("web_available_fetch_backends"),
                default_search_backend=web_config_raw.get("web_search_backend"),
                default_fetch_backend=web_config_raw.get("web_fetch_backend"),
            )
        else:
            web_defs = []
        browser_config_dict = browser_config if isinstance(browser_config, dict) else {}

        # Store web runtime metadata for handler context
        runtime_state = "degraded" if mcp_warnings else "active"
        try:
            # Build the BrowserManager eagerly so every tool call shares one
            # persistent manager. Construction scans the profile directory for
            # stale locks, so it runs off the event loop; it stays inside this
            # block so cancellation rolls back the staged MCP clients.
            new_browser_manager = await asyncio.to_thread(
                _build_browser_manager, browser_config_dict
            )
            effective_lsp_config = resolve_lsp_runtime_config(
                config if isinstance(config, dict) else {}
            )
            self._runtime_metadata = {
                "schema_version": _RUNTIME_METADATA_SCHEMA_VERSION,
                "configure_capabilities": [
                    "mcp_runtime_status_v1",
                    "mcp_credential_reload_v1",
                    LSP_STATUS_CAPABILITY,
                ],
                "legacy_metadata": False,
                "lsp_enabled": effective_lsp_config.enabled,
                "lsp_auto_install": effective_lsp_config.auto_install,
                "lsp_diagnostics_timeout_ms": effective_lsp_config.diagnostics_timeout_ms,
                "lsp_idle_timeout_seconds": effective_lsp_config.idle_timeout_seconds,
                "lsp_max_concurrent_servers": effective_lsp_config.max_concurrent_servers,
                "lsp_python_type_diagnostics": effective_lsp_config.python_type_diagnostics,
                "web_backend": web_config_raw.get("web_backend", "direct"),
                "web_search_backend": web_config_raw.get("web_search_backend", "direct"),
                "web_fetch_backend": web_config_raw.get("web_fetch_backend", "direct"),
                "web_fetch_fallback_browser": web_config_raw.get(
                    "web_fetch_fallback_browser", True
                ),
                "web_searxng_url": web_config_raw.get("web_searxng_url", ""),
                "web_searxng_engines": web_config_raw.get("web_searxng_engines", ""),
                "web_searxng_categories": web_config_raw.get("web_searxng_categories", ""),
                "web_searxng_language": web_config_raw.get("web_searxng_language", ""),
                "web_browser_fetch_session_idle_seconds": web_config_raw.get(
                    "web_browser_fetch_session_idle_seconds", 60
                ),
                "web_browser_fetch_wait_timeout_seconds": web_config_raw.get(
                    "web_browser_fetch_wait_timeout_seconds", 30
                ),
                "web_browser_fetch_navigation_timeout_seconds": web_config_raw.get(
                    "web_browser_fetch_navigation_timeout_seconds", 60
                ),
                "web_browser_fetch_wait_until": web_config_raw.get(
                    "web_browser_fetch_wait_until", "domcontentloaded"
                ),
                "web_browser_fetch_network_idle_after_dom_seconds": web_config_raw.get(
                    "web_browser_fetch_network_idle_after_dom_seconds", 3
                ),
                "web_browser_fetch_headed_fallback_enabled": web_config_raw.get(
                    "web_browser_fetch_headed_fallback_enabled", True
                ),
                "web_concurrency": web_config_raw.get("web_concurrency", {}),
                "web_available_backends": web_backends,
                "web_available_search_backends": web_config_raw.get(
                    "web_available_search_backends",
                    [b for b in web_backends if b != "browser"],
                ),
                "web_available_fetch_backends": web_config_raw.get(
                    "web_available_fetch_backends",
                    [b for b in web_backends if b not in {"brave", "searxng"}],
                ),
                "web_secrets": secrets,
                "controller_url": self.config.controller_url,
                "browser": browser_config_dict,
                "environment": _build_environment_payload(),
                "platform": _build_platform_payload(),
                "mcp_servers": mcp_statuses,
                "warnings": mcp_warnings,
                "mcp_credential_revisions": dict(params.get("mcp_credential_revisions") or {}),
                "local_inference_enabled": inference_config.local_inference_enabled,
            }
            if previous_shell_manager is not None:
                self._runtime_metadata[SHELL_MANAGER_KEY] = previous_shell_manager
            if self._background_shell_completion_callback is not None:
                set_background_shell_completion_callback(
                    self._runtime_metadata,
                    self._background_shell_completion_callback,
                )
                await notify_pending_background_shell_completions(self._runtime_metadata)
            if new_browser_manager is not None:
                self._runtime_metadata[BROWSER_MANAGER_KEY] = new_browser_manager
            get_file_freshness_tracker(self._runtime_metadata)
            try:
                lsp_manager = build_lsp_manager(config if isinstance(config, dict) else {})
            except Exception:
                self._runtime_metadata["lsp_init_failed"] = True
                self._runtime_metadata["lsp_warning"] = "LSP manager initialization failed."
                logger.warning(
                    "Failed to initialize LSP manager for executor runtime", exc_info=True
                )
                lsp_manager = None
            if lsp_manager is not None:
                self._runtime_metadata[LSP_MANAGER_KEY] = lsp_manager
            officecli_config = resolve_officecli_runtime_config(
                config if isinstance(config, dict) else {}
            )
            officecli_status = await ensure_officecli(officecli_config)
            self._runtime_metadata[OFFICECLI_RUNTIME_METADATA_KEY] = officecli_status.metadata()
            self._runtime_metadata["officecli_available"] = officecli_status.available
            self._runtime_metadata["officecli_enabled"] = officecli_status.enabled
            self._runtime_metadata["officecli_auto_install"] = officecli_status.auto_install
            self._runtime_metadata["officecli_version"] = officecli_status.version
            self._runtime_metadata["officecli_platform"] = officecli_status.platform_key
            self._runtime_metadata["officecli_command"] = officecli_status.command
            self._runtime_metadata["officecli_capabilities"] = officecli_status.capabilities or {}
            self._runtime_metadata["officecli_error"] = officecli_status.error
            self._runtime_metadata["officecli_installed_from"] = officecli_status.installed_from
            office_defs = filter_tools_by_executor(
                office_executor_tool_definitions(self._runtime_metadata),
                enabled_tools,
                enabled_tool_groups,
            )
            native_defs = [*native_defs, *office_defs]

            self._configured_tool_definitions = [*native_defs, *web_defs, *discovered_tools]
            native_handlers = executor_tool_handlers()
            allowed_native = {t.name for t in native_defs}
            allowed_web = {t.name for t in web_defs}
            self._tool_handlers = {
                name: handler
                for name, handler in native_handlers.items()
                if name in allowed_native or name in allowed_web
            }
            self._tool_handlers[INTERNAL_PROJECT_CONTEXT_PROBE_TOOL] = handle_project_context_probe
            from cognis.data_sql import INTERNAL_DATA_SQL_TOOL
            from cognis.tools.executor.data_sql import handle_data_sql

            self._tool_handlers[INTERNAL_DATA_SQL_TOOL] = handle_data_sql
            for tool in discovered_tools:
                if tool.source.server_name is not None:
                    self._tool_handlers[tool.name] = self._build_mcp_handler(tool)

            old_clients = self._mcp_clients
            self._mcp_clients = staged_mcp_clients
            self._mcp_credential_revisions = dict(params.get("mcp_credential_revisions") or {})

            # Register skill tool handlers from controller-provided manifests
            skill_manifests_raw = params.get("skill_manifests") or []
            self._runtime_metadata["skill_manifests"] = [
                manifest for manifest in skill_manifests_raw if isinstance(manifest, dict)
            ]
            await self._register_skill_handlers(skill_manifests_raw, secrets)

            if self._inference_handler is None and component_available("inference"):
                from cognis.executor.inference import InferenceHandler

                self._inference_handler = InferenceHandler()
            elif not component_available("inference"):
                self._runtime_metadata["inference_unavailable"] = (
                    "Install cognis-executor[inference] to enable local inference."
                )
            if self._ollama_runtime_handler is None:
                from cognis.executor.ollama_runtime import OllamaRuntimeHandler

                # Its HTTP client loads the TLS CA bundle; build it off the loop.
                ollama_handler = await asyncio.to_thread(OllamaRuntimeHandler, ollama_config)
                self._ollama_runtime_handler = ollama_handler
            else:
                ollama_handler = self._ollama_runtime_handler
                await ollama_handler.reconfigure(ollama_config)
            self._runtime_metadata["ollama_runtime"] = ollama_handler.capability()
            self._local_inference_enabled = (
                inference_config.local_inference_enabled and component_available("inference")
            )
            if self._channel_handler is None and component_available("channels"):
                from cognis.executor.channel_handler import ChannelHandler

                self._channel_handler = ChannelHandler()
            if self._channel_handler is not None:
                self._channel_handler.set_executor_config(config)

            if old_clients is not previous_clients:
                await self._close_clients(old_clients, suppress_cancelled=True)
            elif previous_clients is not staged_mcp_clients:
                # MCP SDK transports use anyio cancel scopes that must be exited
                # from the same asyncio task that entered them.  Keep stale
                # client teardown inline with the message-loop/configure task;
                # closing from a background task leaves async generators for
                # loop shutdown and triggers anyio cross-task scope errors.
                await self._close_clients(previous_clients, suppress_cancelled=True)
            if previous_lsp_manager is not self._runtime_metadata.get(LSP_MANAGER_KEY):
                await cleanup_lsp_manager(previous_lsp_manager, executor_id=self.config.executor_id)
        except BaseException as exc:
            logger.warning(
                "Configure v%d failed during tool/handler setup: %s", requested_version, exc
            )
            current_lsp_manager = self._runtime_metadata.get(LSP_MANAGER_KEY)
            current_browser_manager = self._runtime_metadata.get(BROWSER_MANAGER_KEY)
            self._mcp_clients = previous_clients
            self._tool_handlers = previous_tool_handlers
            self._configured_tool_definitions = previous_tool_definitions
            self._runtime_metadata = previous_runtime_metadata
            self._capability_report = previous_capability_report
            self._mcp_credential_revisions = previous_mcp_credential_revisions
            self._local_inference_enabled = previous_local_inference_enabled
            self._configured = previous_configured
            self._runtime_state = "blocked" if not previous_configured else previous_runtime_state
            if isinstance(
                current_browser_manager, BrowserManager
            ) and current_browser_manager is not previous_runtime_metadata.get(BROWSER_MANAGER_KEY):
                self._browser_cleanup_retainer.retain(current_browser_manager)
            if self._ollama_runtime_handler is not previous_ollama_handler:
                if self._ollama_runtime_handler is not None:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await self._ollama_runtime_handler.close()
                self._ollama_runtime_handler = previous_ollama_handler
            elif previous_ollama_config is not None and self._ollama_runtime_handler is not None:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await self._ollama_runtime_handler.reconfigure(previous_ollama_config)
            if not isinstance(exc, Exception):
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await self._close_clients(staged_mcp_clients, suppress_cancelled=True)
                if current_lsp_manager is not previous_lsp_manager:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await cleanup_lsp_manager(
                            current_lsp_manager,
                            executor_id=self.config.executor_id,
                        )
                raise
            await self._close_clients(staged_mcp_clients, suppress_cancelled=True)
            if current_lsp_manager is not previous_lsp_manager:
                await cleanup_lsp_manager(current_lsp_manager, executor_id=self.config.executor_id)
            await self._send_rpc_error(ws, msg_id, -32021, f"Executor configure failed: {exc}")
            return None

        old_browser_manager = previous_runtime_metadata.get(BROWSER_MANAGER_KEY)
        if isinstance(
            old_browser_manager, BrowserManager
        ) and old_browser_manager is not self._runtime_metadata.get(BROWSER_MANAGER_KEY):
            self._browser_cleanup_retainer.retain(old_browser_manager)
        self._config_version = requested_version
        self._configured = True
        self._runtime_state = runtime_state
        # The probe runs `--version` subprocesses and PATH lookups.
        self._capability_report = await asyncio.to_thread(
            collect_runtime_capabilities,
            desired_tools=enabled_tools if isinstance(enabled_tools, list) else [],
            observed_tools=self._configured_tool_definitions,
            browser_config=browser_config_dict,
            lsp_enabled=bool(self._runtime_metadata.get("lsp_enabled", True)),
            runtime_metadata=self._runtime_metadata,
        )
        self._runtime_metadata["observed_capabilities"] = self._capability_report.model_dump(
            mode="json"
        )
        previous_probe_endpoint = (
            previous_ollama_config.endpoint
            if previous_ollama_config is not None
            else OLLAMA_MANAGED_ENDPOINT
        )
        previous_model_store_path = (
            previous_ollama_config.model_store_path if previous_ollama_config is not None else None
        )
        if (
            ollama_config.endpoint != previous_probe_endpoint
            or ollama_config.model_store_path != previous_model_store_path
        ):
            self._resource_snapshot_collected_at = None
        await self._refresh_resource_snapshot(force=False, return_cached=True)
        logger.info(
            "Configure v%d complete: state=%s, %d tool(s), %d MCP client(s)%s",
            requested_version,
            runtime_state,
            len(self._configured_tool_definitions),
            len(self._mcp_clients),
            f", warnings: {mcp_warnings}" if mcp_warnings else "",
        )
        if msg_id is not None:
            await self._send_rpc_result(
                ws,
                msg_id,
                {
                    "status": "configured",
                    "applied_version": self._config_version,
                    "ready": True,
                    "runtime_state": runtime_state,
                    "observed_at": datetime.now(UTC).isoformat(),
                    "capabilities": {
                        "durable_tool_receipts": self._call_journal is not None,
                        "binary_transfers": True,
                        "mcp_credential_bindings": True,
                        "tools": [tool.name for tool in self._configured_tool_definitions],
                        "inference": self._local_inference_enabled,
                        "local_inference": self._local_inference_enabled,
                        "inference_models": [],
                        "inference_type": "litellm_proxy",
                        "channels": True,
                        "local_model_runtime": self._ollama_runtime_handler.capability()
                        if self._ollama_runtime_handler is not None
                        and self._local_inference_enabled
                        else None,
                    },
                    "observed_tools": [
                        tool.model_dump(mode="json") for tool in self._configured_tool_definitions
                    ],
                    "observed_capabilities": self._capability_report.model_dump(mode="json"),
                    "config_keys": sorted(config.keys()) if isinstance(config, dict) else [],
                    "environment": self._runtime_metadata.get("environment")
                    or _build_environment_payload(),
                    "runtime_metadata": self._public_runtime_metadata(),
                },
            )

    async def _handle_mcp_credential_reload(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> None:
        try:
            retired_clients: dict[str, MCPClient] | None = None
            async with asyncio.timeout(50.0):
                async with self._runtime_config_lock:
                    retired_clients = await self._handle_mcp_credential_reload_unlocked(
                        ws, msg_id, params
                    )
        except TimeoutError:
            if msg_id is not None:
                await self._send_rpc_result(
                    ws,
                    msg_id,
                    {"state": "busy", "reason": "credential_reload_deadline_exceeded"},
                )
            return None
        if retired_clients:
            await self._close_clients(retired_clients, suppress_cancelled=True)

    async def _handle_mcp_retry(self, ws: Any, msg_id: str | None, params: dict[str, Any]) -> None:
        """Stage failed MCP servers without blocking the message loop or healthy tools."""
        version = params.get("config_version")
        clients: dict[str, MCPClient] = {}
        async with self._runtime_config_lock:
            if version != self._config_version or self._runtime_state not in {"active", "degraded"}:
                await self._send_rpc_result(ws, msg_id, {"state": "superseded"})
                return
            failed_ids = {
                item["server_id"]
                for item in self._runtime_metadata.get("mcp_servers", [])
                if item.get("status") == "failed"
                and not item.get("authorization_required")
                and item.get("timed_out")
            }
            servers = [
                MCPServerConfig.model_validate(item)
                for item in params.get("mcp_servers", [])
                if item.get("server_id") in failed_ids
            ]
        try:
            async with asyncio.timeout(90.0):
                clients, tools, statuses, warnings = await self._prepare_mcp_runtime(
                    servers, dict(params.get("secrets") or {})
                )
            async with self._runtime_config_lock:
                if version != self._config_version or self._runtime_state not in {
                    "active",
                    "degraded",
                }:
                    await self._send_rpc_result(ws, msg_id, {"state": "superseded"})
                    return
                # Another credential reload may have recovered this server while
                # preparation was in flight. Never replace an active client.
                if any(key in self._mcp_clients for key in clients):
                    await self._send_rpc_result(ws, msg_id, {"state": "superseded"})
                    return
                self._mcp_clients.update(clients)
                clients = {}
                self._configured_tool_definitions.extend(tools)
                for tool in tools:
                    self._tool_handlers[tool.name] = self._build_mcp_handler(tool)
                retried_ids = {server.server_id for server in servers}
                failed_warnings = {
                    f"MCP server {item['name']} failed during {item.get('phase')}."
                    for item in self._runtime_metadata.get("mcp_servers", [])
                    if item.get("server_id") in retried_ids
                }
                self._runtime_metadata["mcp_servers"] = [
                    item
                    for item in self._runtime_metadata.get("mcp_servers", [])
                    if item.get("server_id") not in retried_ids
                ] + statuses
                previous_warnings = self._runtime_metadata.get("warnings", [])
                self._runtime_metadata["warnings"] = [
                    warning for warning in previous_warnings if warning not in failed_warnings
                ] + warnings
                self._runtime_state = "degraded" if self._runtime_metadata["warnings"] else "active"
                report = self._capability_report
                self._capability_report = (
                    report.model_copy(
                        update={
                            "observed_tools": [
                                tool.name for tool in self._configured_tool_definitions
                            ],
                            "observed_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    if report is not None
                    else await self._current_capability_report()
                )
                self._runtime_metadata["observed_capabilities"] = (
                    self._capability_report.model_dump(mode="json")
                )
                await self._notify_tools_changed(ws)
                await self._send_rpc_result(
                    ws,
                    msg_id,
                    {
                        "state": "applied",
                        "runtime_state": self._runtime_state,
                        "applied_version": self._config_version,
                        "observed_tools": [
                            tool.model_dump(mode="json")
                            for tool in self._configured_tool_definitions
                        ],
                        "runtime_metadata": self._public_runtime_metadata(),
                    },
                )
        finally:
            if clients:
                await self._close_clients(clients, suppress_cancelled=True)

    async def _handle_mcp_credential_reload_unlocked(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> dict[str, MCPClient] | None:
        """Stage and replace one OAuth MCP client without changing runtime state."""

        async def _respond(payload: dict[str, Any]) -> None:
            if msg_id is not None:
                await self._send_rpc_result(ws, msg_id, payload)

        if not self._configured or self._runtime_state not in {"active", "degraded"}:
            await _respond({"state": "executor_unavailable"})
            return None
        server_raw = params.get("server")
        revision_raw = params.get("credential_revision")
        if not isinstance(server_raw, dict) or not isinstance(revision_raw, dict):
            await self._send_rpc_error(
                ws, msg_id, -32602, "MCP server and credential revision are required"
            )
            return None
        try:
            server = MCPServerConfig.model_validate(server_raw)
        except Exception:
            await self._send_rpc_error(ws, msg_id, -32602, "Invalid MCP server configuration")
            return None
        server_id = str(server.server_id or "")
        token_id = revision_raw.get("token_id")
        token_version = revision_raw.get("token_version")
        if (
            not server_id
            or not isinstance(token_id, str)
            or not token_id
            or not isinstance(token_version, int)
            or token_version < 1
        ):
            await self._send_rpc_error(ws, msg_id, -32602, "Invalid MCP credential revision")
            return None
        revision: dict[str, str | int] = {
            "token_id": token_id,
            "token_version": token_version,
        }
        current_revision = self._mcp_credential_revisions.get(server_id)
        if current_revision == revision or (
            isinstance(current_revision, dict)
            and current_revision.get("token_id") == token_id
            and int(current_revision.get("token_version") or 0) >= token_version
        ):
            await _respond(
                {
                    "state": "unchanged",
                    "server_id": server_id,
                    "credential_revision": current_revision or revision,
                }
            )
            return None

        secrets_raw = params.get("secrets")
        secrets = (
            {str(key): str(value) for key, value in secrets_raw.items()}
            if isinstance(secrets_raw, dict)
            else {}
        )
        staged_clients, staged_tools, statuses, warnings = await self._prepare_mcp_runtime(
            [server], secrets
        )
        server_key = runtime_mcp_server_key(server)
        staged_client = staged_clients.get(server_key)
        if staged_client is None:
            status = statuses[0] if statuses else {}
            await _respond(
                {
                    "state": "failed",
                    "server_id": server_id,
                    "error_class": status.get("error_class", "connection_failed"),
                    "warnings": warnings[:3],
                }
            )
            return None
        current_client = self._mcp_clients.get(server_key)
        if current_client is None:
            await self._close_clients(staged_clients, suppress_cancelled=True)
            await _respond(
                {
                    "state": "full_reconfigure_required",
                    "server_id": server_id,
                    "reason": "server_not_in_runtime",
                }
            )
            return None
        current_tools = [
            tool for tool in self._configured_tool_definitions if tool.source.server_id == server_id
        ]
        if _mcp_tool_contracts(current_tools) != _mcp_tool_contracts(staged_tools):
            await self._close_clients(staged_clients, suppress_cancelled=True)
            await _respond(
                {
                    "state": "full_reconfigure_required",
                    "server_id": server_id,
                    "reason": "tool_contract_changed",
                }
            )
            return None

        deadline = asyncio.get_running_loop().time() + max(
            1.0, min(float(server.timeout_seconds), 10.0)
        )
        while (
            self._mcp_client_active_calls.get(server_key, 0) > 0
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.05)
        if self._mcp_client_active_calls.get(server_key, 0) > 0:
            await self._close_clients(staged_clients, suppress_cancelled=True)
            await _respond(
                {
                    "state": "busy",
                    "server_id": server_id,
                    "reason": "in_flight_calls_did_not_drain",
                }
            )
            return None

        self._mcp_clients[server_key] = staged_client
        self._mcp_credential_revisions[server_id] = revision
        self._runtime_metadata["mcp_credential_revisions"] = dict(self._mcp_credential_revisions)
        logger.info(
            "MCP: reloaded credentials without executor reconfigure",
            extra={
                "extra_data": {
                    "server_id": server_id,
                    "token_version": token_version,
                }
            },
        )
        await _respond(
            {
                "state": "applied",
                "server_id": server_id,
                "credential_revision": revision,
            }
        )
        return {server_key: current_client}

    async def _register_skill_handlers(
        self, skill_manifests_raw: list[dict[str, Any]], secrets: dict[str, str]
    ) -> None:
        """Register executable skill tool handlers from controller-provided manifests.

        Each manifest contains skill metadata, tool specs with recipes,
        and asset references with controller-signed URLs for on-demand staging.
        """
        for manifest in skill_manifests_raw:
            skill_id = manifest.get("skill_id", "")
            skill_tools = manifest.get("tools", [])
            asset_manifest = manifest.get("asset_manifest", [])

            # Register handlers for each tool in this skill
            for tool_spec in skill_tools:
                tool_name = tool_spec.get("qualified_name") or tool_spec.get("name", "")
                recipe = tool_spec.get("recipe")
                if not tool_name or not recipe:
                    continue

                tool_def = ToolDefinition(
                    name=tool_name,
                    description=tool_spec.get("description", ""),
                    parameters=tool_spec.get("parameters", {"type": "object", "properties": {}}),
                    source=ToolSource(
                        type="skill",
                        skill_id=skill_id,
                        skill_version_id=manifest.get("version_id"),
                    ),
                    category="skill",
                    read_only=bool(tool_spec.get("read_only", False)),
                    non_bypassable=True,
                    timeout_seconds=int(tool_spec.get("timeout_seconds", 60)),
                )
                self._configured_tool_definitions.append(tool_def)
                self._tool_handlers[tool_name] = self._build_skill_recipe_handler(
                    recipe,
                    asset_manifest,
                    secrets,
                    manifest,
                )

    def _build_skill_recipe_handler(
        self,
        recipe: dict[str, Any],
        asset_manifest: list[dict[str, Any]],
        secrets: dict[str, str],
        skill_manifest: dict[str, Any],
    ) -> Any:
        """Build a handler closure for a skill tool recipe."""
        import asyncio
        import hashlib
        import shutil
        import tempfile
        from pathlib import Path

        import httpx

        mode = recipe.get("mode", "command")
        entry = recipe.get("entry", "")
        recipe_args = recipe.get("args", [])
        recipe_env = recipe.get("env", {})
        recipe_timeout = recipe.get("timeout_seconds", 60)
        working_dir = recipe.get("working_dir")
        secret_placeholders = recipe.get("secret_placeholders", [])

        def resolve_staged_path(base_dir: Path, relative_path: str) -> Path:
            target = (base_dir / relative_path).resolve()
            if not target.is_relative_to(base_dir.resolve()):
                raise ValueError(f"Unsafe recipe path rejected: {relative_path}")
            return target

        async def handler(arguments: dict[str, Any], context: Any) -> str:
            staging_dir = Path(tempfile.mkdtemp(prefix="cognis_skill_"))
            try:
                try:

                    async def _run() -> str:
                        proc: asyncio.subprocess.Process | None = None
                        prepared_bundle = []
                        async with httpx.AsyncClient(timeout=recipe_timeout) as client:
                            for asset in asset_manifest:
                                filename = asset.get("filename", "")
                                asset_url = asset.get("url", "")
                                expected_hash = asset.get("content_hash", "")
                                if not filename or not asset_url:
                                    continue
                                asset_path = resolve_staged_path(staging_dir, filename)
                                asset_path.parent.mkdir(parents=True, exist_ok=True)
                                try:
                                    response = await client.get(asset_url)
                                    response.raise_for_status()
                                except Exception as exc:
                                    return f"Failed to stage asset {filename}: {exc}"
                                content = response.content
                                if expected_hash:
                                    actual_hash = hashlib.sha256(content).hexdigest()
                                    if actual_hash != expected_hash:
                                        return f"Asset hash mismatch for {filename}"
                                asset_path.write_bytes(content)
                                import base64

                                prepared_bundle.append(
                                    {
                                        **asset,
                                        "content_b64": base64.b64encode(content).decode(),
                                        "size_bytes": len(content),
                                    }
                                )

                        env = dict(os.environ)
                        env.update(recipe_env)
                        for placeholder in secret_placeholders:
                            if placeholder in secrets:
                                env[placeholder] = secrets[placeholder]
                        env["SKILL_STAGING_DIR"] = str(staging_dir)

                        cwd = (
                            resolve_staged_path(staging_dir, working_dir)
                            if working_dir
                            else staging_dir
                        )

                        if mode == "script":
                            script_path = resolve_staged_path(staging_dir, entry)
                            if not script_path.exists():
                                return f"Script not found: {entry}"
                            script_path.chmod(0o755)
                            # Older controller manifests lack owner scoping. Preserve their
                            # existing recipe execution during rolling upgrades.
                            if script_path.suffix == ".py" and skill_manifest.get("owner_email"):
                                from cognis.executor.skill_assets import prepare_skill_assets

                                prepared = await prepare_skill_assets(
                                    {
                                        "owner_email": skill_manifest["owner_email"],
                                        "skill_id": skill_manifest["skill_id"],
                                        "version_id": skill_manifest["version_id"],
                                        "assets": prepared_bundle,
                                    }
                                )
                                environment = prepared["python_environment"]
                                if not environment["ready"]:
                                    return (
                                        "Python environment incomplete; assets might not be "
                                        f"runnable: {environment.get('error')}"
                                    )
                                cmd = [environment["python_path"], str(script_path), *recipe_args]
                            else:
                                cmd = [str(script_path), *recipe_args]
                        elif mode == "command":
                            cmd = [entry, *recipe_args]
                        else:
                            return f"Unsupported recipe mode: {mode}"

                        for key, value in arguments.items():
                            cmd = [c.replace(f"{{{key}}}", str(value)) for c in cmd]
                            env[f"SKILL_ARG_{key.upper()}"] = str(value)

                        proc = await asyncio.create_subprocess_exec(
                            *cmd,
                            cwd=str(cwd),
                            env=env,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        try:
                            stdout, stderr = await proc.communicate()
                        except asyncio.CancelledError:
                            if proc.returncode is None:
                                proc.kill()
                                await proc.wait()
                            raise
                        output = stdout.decode(errors="replace")
                        if proc.returncode != 0:
                            err = stderr.decode(errors="replace")
                            return f"Exit code {proc.returncode}\n{output}\n{err}".strip()
                        return output

                    return await asyncio.wait_for(_run(), timeout=recipe_timeout)
                except TimeoutError:
                    return f"Skill tool execution timed out after {recipe_timeout}s"
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)

        return handler

    async def _handle_lsp_status(self, ws: Any, msg_id: str | None, _: dict[str, Any]) -> None:
        report = await build_lsp_status_report(
            manager=self._runtime_metadata.get(LSP_MANAGER_KEY),
            executor_id=self.config.executor_id,
            executor_type="websocket",
            source=self._runtime_metadata,
            warnings=list(self._runtime_metadata.get("warnings") or []),
        )
        await self._send_rpc_result(ws, msg_id, report.model_dump(mode="json"))

    async def _handle_background_shell_status(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        statuses = await list_background_shell_statuses(
            self._runtime_metadata,
            include_completed=bool(params.get("include_completed", False)),
        )
        await self._send_rpc_result(ws, msg_id, {"shells": statuses})

    async def _handle_background_shell_stop(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        shell_id = params.get("shell_id")
        conversation_id = params.get("conversation_id")
        incarnation = params.get("incarnation")
        if not all(
            isinstance(value, str) and value for value in (shell_id, conversation_id, incarnation)
        ):
            await self._send_rpc_error(
                ws, msg_id, -32602, "shell_id, conversation_id and incarnation are required"
            )
            return
        result = await stop_background_shell_for_user(
            self._runtime_metadata,
            shell_id=str(shell_id),
            conversation_id=str(conversation_id),
            incarnation=str(incarnation),
        )
        await self._send_rpc_result(ws, msg_id, result)

    async def _handle_file_digest(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        from cognis.executor.file_digest import file_digests

        try:
            result = await file_digests(params)
        except (ValueError, TypeError) as exc:
            await self._send_rpc_error(ws, msg_id, -32602, f"File digest failed: {exc}")
            return
        await self._send_rpc_result(ws, msg_id, result)

    async def _handle_skill_assets_prepare(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        from cognis.executor.skill_assets import prepare_skill_assets

        try:
            result = await prepare_skill_assets(params)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            # Exception text can contain asset content or paths; retain locations only.
            logger.error(
                "Skill asset preparation failed",
                extra={
                    "extra_data": {
                        "executor_id": self.config.executor_id,
                        "rpc_id": msg_id,
                        "skill_id": params.get("skill_id"),
                        "version_id": params.get("version_id"),
                        "error_type": type(exc).__name__,
                        "errno": exc.errno if isinstance(exc, OSError) else None,
                        "frames": [
                            {
                                "module": frame.f_globals.get("__name__"),
                                "function": frame.f_code.co_name,
                                "line": line,
                            }
                            for frame, line in traceback.walk_tb(exc.__traceback__)
                        ],
                    }
                },
            )
            await self._send_rpc_error(
                ws,
                msg_id,
                -32602,
                f"Skill asset preparation failed: {type(exc).__name__}: {exc}",
            )
            return
        await self._send_rpc_result(ws, msg_id, result)

    async def _notify_tools_changed(self, ws: Any) -> None:
        await self._send_ws(
            ws,
            json.dumps({"jsonrpc": "2.0", "method": "executor.tools_changed", "params": {}}),
        )

    async def _handle_tool_list(self, ws: Any, msg_id: str | None) -> None:
        if msg_id is None:
            return
        await self._send_rpc_result(
            ws,
            msg_id,
            {
                "tools": [
                    tool.model_dump(mode="json") for tool in self._configured_tool_definitions
                ],
                "catalog_notifications": not self._runtime_config_lock.locked(),
            },
        )

    async def _handle_deduplicated_tool_execute(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        try:
            await self._handle_tool_execute(ws, msg_id, params)
        finally:
            self._same_turn_tool_call_deduplicator.release(params)

    async def _handle_tool_execute(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        call_id = params.get("call_id", msg_id or uuid.uuid4().hex)
        if not self._configured or self._runtime_state not in {"active", "degraded"}:
            try:
                await self._send_tool_execution_result(
                    ws,
                    msg_id,
                    params,
                    {
                        "call_id": call_id,
                        "output": (
                            "Executor is not configured or ready yet. "
                            f"Current runtime state: {self._runtime_state}."
                        ),
                        "is_error": True,
                        "duration_ms": 0,
                    },
                )
            finally:
                self._active_calls.pop(call_id, None)
                self._settle_call(str(call_id), "failed")
            return

        tool_name = params.get("tool_name", "")
        arguments = params.get("arguments", {})
        timeout_seconds = params.get("timeout_seconds")
        start = perf_counter()
        send_lock = asyncio.Lock()
        request_runtime_metadata = params.get("runtime_metadata")
        if not isinstance(request_runtime_metadata, dict):
            request_runtime_metadata = {}
        if str(call_id) not in self._call_records:
            self._register_call(
                str(call_id),
                str(tool_name),
                turn_id=request_runtime_metadata.get("turn_id"),
            )
        terminal_state = "failed"
        result: ToolResult | None = None
        result_payload: dict[str, Any] | None = None
        tool_definition = next(
            (
                definition
                for definition in self._configured_tool_definitions
                if definition.name == tool_name
            ),
            None,
        )
        tool_server_id = (
            getattr(getattr(tool_definition, "source", None), "server_id", None)
            if tool_definition is not None
            else None
        )
        try:
            handler = self._tool_handlers.get(tool_name)
            if handler is None:
                result = ToolResult(
                    output=f"Tool '{tool_name}' not available on this executor.", is_error=True
                )
            else:
                from cognis.core.tool_arguments import validate_tool_arguments
                from cognis.models.tool import tool_input_schema

                definition = next(
                    (tool for tool in self._configured_tool_definitions if tool.name == tool_name),
                    None,
                )
                expected_hash = request_runtime_metadata.get("tool_contract_hash")
                local_hash = (
                    definition.descriptor.schema_hash
                    if definition is not None and definition.descriptor is not None
                    else None
                )
                if local_hash is not None and expected_hash != local_hash:
                    result = ToolResult(
                        output="Controller and executor tool contracts do not match.",
                        is_error=True,
                        metadata={
                            "code": "tool_contract_mismatch",
                            "expected_hash": expected_hash,
                            "local_hash": local_hash,
                        },
                    )
                    await self._send_tool_execution_result(
                        ws,
                        msg_id,
                        params,
                        {
                            "call_id": call_id,
                            **result.model_dump(mode="json"),
                        },
                    )
                    return
                validation_error = validate_tool_arguments(
                    tool_name,
                    arguments,
                    schema=tool_input_schema(definition) if definition is not None else None,
                )
                if validation_error is not None:
                    result = ToolResult(
                        output=json.dumps(validation_error.as_tool_result()),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    )
                    await self._send_tool_execution_result(
                        ws,
                        msg_id,
                        params,
                        {
                            "call_id": call_id,
                            **result.model_dump(mode="json"),
                        },
                    )
                    return
                tool_call = ToolCall(call_id=call_id, name=tool_name, arguments=arguments)
                from cognis.models.tool import ExecutorHandle
                from cognis.tools.registry import ToolExecutionContext

                ctx = ToolExecutionContext(
                    executor_handle=ExecutorHandle(
                        executor_id=self.config.executor_id,
                        executor_type="remote",
                    ),
                    runtime_metadata={
                        **self._runtime_metadata,
                        **request_runtime_metadata,
                    },
                    shared_runtime_metadata=self._runtime_metadata,
                    execution_scope_id=str(
                        params.get("execution_scope_id")
                        or f"{self.config.executor_id}:{self._runtime_metadata.get('user_email', 'runtime')}"
                    ),
                )
                ctx.runtime_metadata["_program_runtime"] = self._program_runtime

                async def _program_rpc_call(payload: dict[str, Any]) -> dict[str, Any]:
                    return await self._call_controller_program_tool(payload)

                ctx.runtime_metadata["_program_rpc_call"] = _program_rpc_call

                async def _send_tool_chunk(delta: str, stream: str | None) -> None:
                    # Progress is advisory. Losing the socket mid-execution must
                    # not abort the tool; the terminal result is authoritative.
                    with contextlib.suppress(Exception):
                        async with send_lock:
                            await self._send_ws(
                                ws,
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "method": "tool.progress",
                                        "params": {
                                            "call_id": call_id,
                                            "tool_name": tool_name,
                                            "delta": delta,
                                            "stream": stream,
                                        },
                                    }
                                ),
                            )

                ctx.output_chunk_callback = _send_tool_chunk
                background_control = ToolBackgroundControl()
                ctx.background_control = background_control
                self._background_controls[str(call_id)] = background_control

                async def _invoke() -> Any:
                    raw_result = await handler(tool_call.arguments, ctx)
                    normalized = _normalize_result(raw_result, 0)
                    return normalized.model_copy(
                        update={
                            "attachments": await ctx.binary_transfers.prepare_attachments(
                                normalized.attachments
                            )
                        }
                    )

                raw = await _invoke_with_timeout(tool_name, timeout_seconds, _invoke)
                result = _normalize_result(raw, int((perf_counter() - start) * 1000))
                terminal_state = "failed" if result.is_error else "completed"
        except TimeoutError:
            result = ToolResult(
                output="Tool execution timed out.",
                is_error=True,
                metadata={"code": "tool_execution_timeout", "retryable": False},
            )
        except asyncio.CancelledError as exc:
            result = ToolResult(
                output="Tool execution cancelled.",
                is_error=True,
                metadata=(
                    {
                        "code": "executor_shutdown",
                        "execution_interrupted": True,
                        "executor_id": self.config.executor_id,
                        "delivery_state": "accepted_unknown",
                        "same_executor_only": True,
                        "transport": {"executor_instance_id": self.executor_instance_id},
                    }
                    if exc.args == ("executor_shutdown",)
                    else {"code": "tool_execution_cancelled"}
                ),
            )
            terminal_state = "cancelled"
        except MCPClientError as exc:
            authorization_required = exc.authorization_required
            error_detail = (
                exc.auth_error
                if authorization_required
                else f"HTTP {exc.status_code}"
                if exc.status_code is not None
                else exc.error_class
            )
            result = ToolResult(
                output=(
                    f"MCP authentication failed: {error_detail}"
                    if authorization_required
                    else f"MCP request failed: {error_detail}"
                ),
                is_error=True,
                duration_ms=int((perf_counter() - start) * 1000),
                metadata={
                    "mcp_auth_error": authorization_required,
                    "mcp_error": True,
                    "server_id": tool_server_id,
                    "server_name": exc.server_name,
                    "phase": exc.phase,
                    "status_code": exc.status_code,
                    "auth_error": exc.auth_error,
                    "authorization_required": authorization_required,
                    "www_authenticate": exc.www_authenticate,
                    "authorization_challenge": exc.authorization_challenge,
                    # A call that timed out may still have run on the server.
                    **(
                        {"outcome_certainty": "unknown"}
                        if exc.timed_out and exc.phase == "call_tool"
                        else {}
                    ),
                },
            )
        except BrowserLifecycleError as exc:
            result = ToolResult(
                output=str(exc),
                is_error=True,
                duration_ms=int((perf_counter() - start) * 1000),
                metadata={"browser_lifecycle_error": exc.code},
            )
        except CircuitBreakerError as exc:
            dependency = f" '{exc.name}'" if exc.name else ""
            result = ToolResult(
                output=(
                    f"Tool dependency{dependency} is temporarily unavailable because its "
                    "circuit breaker is open. "
                    f"Retry after {exc.retry_after_seconds:.1f} seconds."
                ),
                is_error=True,
                duration_ms=int((perf_counter() - start) * 1000),
                metadata={
                    "code": "tool_dependency_circuit_open",
                    "retryable": True,
                    "circuit": exc.metadata(),
                },
            )
        except Exception as exc:
            result = ToolResult(
                output=f"Tool execution failed: {str(exc)[:500]}",
                is_error=True,
                duration_ms=int((perf_counter() - start) * 1000),
            )
        finally:
            if result is not None:
                result_payload = {
                    "call_id": call_id,
                    "output": result.output,
                    "is_error": result.is_error,
                    "duration_ms": result.duration_ms,
                    "metadata": result.metadata,
                    "attachments": result.attachments,
                    "structured_content": result.structured_content,
                }
            self._active_calls.pop(call_id, None)
            self._background_controls.pop(str(call_id), None)
            self._settle_call(str(call_id), terminal_state, result=result_payload)

        if result_payload is None:
            return
        # A closed socket must not discard the outcome: it stays fetchable via
        # tool.result_fetch from memory and, across a restart, the dead letters.
        with contextlib.suppress(Exception):
            async with send_lock:
                await self._deliver_result(ws, msg_id, str(call_id), result_payload, params)

    async def _handle_browser_session_terminal(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> None:
        manager = self._runtime_metadata.get(BROWSER_MANAGER_KEY)
        retainer = self._browser_cleanup_retainer
        raw_owner = params.get("owner")
        if not isinstance(raw_owner, dict):
            await self._send_rpc_error(
                ws,
                msg_id,
                -32602,
                "browser.session_terminal requires owner metadata",
            )
            return
        try:
            owner = BrowserSessionOwner.from_dict(raw_owner)
            if not owner.execution_scope_id:
                await self._send_rpc_error(
                    ws,
                    msg_id,
                    -32602,
                    "browser.session_terminal requires a non-empty execution scope",
                )
                return
            closed = 0
            if isinstance(manager, BrowserManager):
                closed += await manager.mark_owner_terminal(owner)
            if isinstance(retainer, BrowserManagerCleanupRetainer):
                closed += await retainer.mark_owner_terminal(owner)
            # A terminal descendant session shares its parent's conversation and
            # therefore its conversation-scoped Python kernel; ending the child
            # must not make the parent's kernel permanently terminal.
            for scope_id in {owner.execution_scope_id, owner.session_id}:
                if scope_id:
                    result = await self._program_runtime.terminate_scope(
                        scope_id, reason="conversation_terminal"
                    )
                    closed += int(result["closed"])
        except BrowserLifecycleError as exc:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32020,
                str(exc),
                data={"code": exc.code, "retryable": True},
            )
            return
        except ProgramRuntimeError as exc:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32021,
                str(exc),
                data={"code": exc.code, "retryable": exc.retryable},
            )
            return
        await self._send_rpc_result(ws, msg_id, {"closed": closed, "complete": True})

    async def _handle_llm_cancel(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> None:
        """Reconcile cancellation without blocking the WebSocket reader."""
        request_id = str(params.get("request_id") or "")
        task = self._active_calls.get(f"llm:{request_id}")
        result: dict[str, Any] = {"request_id": request_id, "cancelled": task is not None}
        if task is not None:
            task.cancel()
            try:
                done, _ = await asyncio.wait({task}, timeout=3)
                if task in done:
                    task.result()
            except ExecutorUsageCancelled as exc:
                metadata = exc.result.get("backend_metadata")
                if isinstance(metadata, dict):
                    result["backend_metadata"] = metadata
            except (asyncio.CancelledError, TimeoutError):
                pass
        if msg_id is not None:
            await self._send_rpc_result(ws, msg_id, result)

    async def _handle_llm_complete(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Keep observation state request-owned through cancellation acknowledgement."""
        observer = executor_observer(params.get("backend_metadata"))
        try:
            await self._run_llm_complete(ws, msg_id, params, usage_observer=observer)
        except asyncio.CancelledError:
            if observer is not None:
                raise ExecutorUsageCancelled(observer.attach({})) from None
            raise
        return None

    async def _run_llm_complete(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
        *,
        usage_observer: ExecutorUsageObserver | None,
    ) -> None:
        if params.get("speech_operation"):
            await self._send_rpc_result(ws, msg_id, {"status": "streaming"})
            request_id = str(params["request_id"])
            cancelled = False
            try:
                async with contextlib.aclosing(
                    self._speech_streams.stream(
                        params, usage_binding=usage_observer.binding if usage_observer else None
                    )
                ) as events:
                    async for event in events:
                        speech_chunk = {
                            "request_id": request_id,
                            "speech": event.model_dump(mode="json", exclude_none=True),
                        }
                        if usage_observer is not None and event.type == "start":
                            speech_chunk = usage_observer.attach(speech_chunk)
                        await self._send_ws(
                            ws,
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "llm.chunk",
                                    "params": speech_chunk,
                                }
                            ),
                        )
                speech_terminal = {"request_id": request_id}
            except asyncio.CancelledError:
                cancelled = True
                speech_terminal = {"request_id": request_id, "error": "Speech streaming cancelled"}
            except Exception:
                speech_terminal = {"request_id": request_id, "error": "Speech streaming failed"}
            if usage_observer is not None:
                speech_terminal = usage_observer.attach(speech_terminal)
            await self._send_ws(
                ws,
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "llm.done",
                        "params": speech_terminal,
                    }
                ),
            )
            if cancelled:
                raise asyncio.CancelledError
            return
        if self._inference_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Inference handler unavailable")
            return

        request_id = params.get("request_id", msg_id or uuid.uuid4().hex)
        if params.get("stream") is False:
            try:
                response = await self._inference_handler.generate(
                    model=str(params.get("model", "")),
                    messages=list(params.get("messages", [])),
                    request_kwargs=dict(params.get("request_kwargs") or {}),
                    request_id=str(request_id),
                    backend=params.get("backend"),
                    provider_id=params.get("provider_id"),
                    owner_email=params.get("owner_email"),
                    backend_metadata=params.get("backend_metadata"),
                    usage_observer=usage_observer,
                )
            except Exception as exc:
                from cognis.providers.llm.errors import build_mid_stream_error_chunk

                response = build_mid_stream_error_chunk(exc)
                if usage_observer is not None:
                    response = usage_observer.attach(response)
            await self._send_rpc_result(ws, msg_id, json_safe_inference_payload(response))
            return
        if msg_id is not None:
            await self._send_rpc_result(ws, msg_id, {"status": "streaming"})

        request_kwargs = dict(params.get("request_kwargs") or {})

        async for chunk in self._inference_handler.stream_complete(
            model=str(params.get("model", "")),
            messages=list(params.get("messages", [])),
            request_kwargs=request_kwargs,
            request_id=str(request_id),
            backend=params.get("backend") if isinstance(params.get("backend"), str) else None,
            provider_id=params.get("provider_id")
            if isinstance(params.get("provider_id"), str)
            else None,
            owner_email=params.get("owner_email")
            if isinstance(params.get("owner_email"), str)
            else None,
            backend_metadata=params.get("backend_metadata")
            if isinstance(params.get("backend_metadata"), dict)
            else None,
            usage_observer=usage_observer,
        ):
            safe_chunk = json_safe_inference_payload(chunk)
            if not isinstance(safe_chunk, dict):
                safe_chunk = {}
            if chunk.get("done"):
                terminal: LLMStreamTerminal = {
                    "usage": safe_chunk.get("usage", {}),
                    "finish_reason": safe_chunk.get("finish_reason", "stop"),
                    "response_status": safe_chunk.get("response_status", "completed"),
                    "error": safe_chunk.get("error"),
                    "response_error": safe_chunk.get("response_error"),
                    "backend_metadata": safe_chunk.get("backend_metadata"),
                }
                incomplete_details = response_incomplete_details(
                    safe_chunk.get("response_incomplete_details")
                )
                if incomplete_details is not None:
                    terminal["response_incomplete_details"] = incomplete_details
                await self._send_ws(
                    ws,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "llm.done",
                            "params": {"request_id": request_id, **terminal},
                        }
                    ),
                )
            else:
                chunk_params: dict[str, Any] = {
                    "request_id": request_id,
                    "content": safe_chunk.get("content"),
                    "tool_calls": safe_chunk.get("tool_calls"),
                    "reasoning_content": safe_chunk.get("reasoning_content"),
                    "reasoning": safe_chunk.get("reasoning"),
                    "refusal": safe_chunk.get("refusal"),
                    "index": safe_chunk.get("index", 0),
                }
                # Structured stream fields (thinking block boundaries, raw
                # Responses output items, apply_patch progress, liveness
                # markers) — required for executor-routed inference to match
                # controller-direct behavior.
                for extra_key in (
                    "backend_metadata",
                    "anthropic_native_events",
                    "reasoning_part_boundary",
                    "tool_progress",
                    "responses_output_item",
                    "provider_event_type",
                    "response_item_id",
                    "content_source",
                    "response_message_phase",
                    "provider_thinking_blocks",
                ):
                    if safe_chunk.get(extra_key) is not None:
                        chunk_params[extra_key] = safe_chunk[extra_key]
                await self._send_ws(
                    ws,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "llm.chunk",
                            "params": chunk_params,
                        }
                    ),
                )

    async def _handle_llm_discover_voices(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._inference_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Inference handler unavailable")
            return
        try:
            if params.get("preset") != "elevenlabs":
                raise ValueError("Voice discovery is not supported for this provider")
            from cognis.providers.llm.elevenlabs import discover_voices

            voices = await discover_voices(
                base_url=str(params.get("base_url") or ""),
                api_key=str(params.get("api_key") or ""),
            )
            await self._send_rpc_result(ws, msg_id, {"voices": voices})
        except Exception:
            await self._send_rpc_error(ws, msg_id, -32000, "Voice discovery failed")

    async def _handle_llm_discover_models(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._inference_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Inference handler unavailable")
            return

        try:
            models = await self._inference_handler.discover_models(
                preset=str(params.get("preset", "")),
                base_url=str(params.get("base_url", "")),
                api_key=str(params.get("api_key") or ""),
                **({"aws_config": params["aws_config"]} if params.get("aws_config") else {}),
            )
            safe_models = json_safe_inference_payload(models)
            await self._send_rpc_result(
                ws,
                msg_id,
                {"models": safe_models if isinstance(safe_models, list) else []},
            )
        except Exception as exc:
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_local_model_status(self, ws: Any, msg_id: str | None) -> None:
        if self._ollama_runtime_handler is None:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32601,
                "Managed Ollama runtime unavailable",
            )
            return
        status = await self._ollama_runtime_handler.inspect()
        await self._send_rpc_result(ws, msg_id, status.model_dump(mode="json"))

    async def _handle_local_model_show(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> None:
        if self._ollama_runtime_handler is None:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32601,
                "Managed Ollama runtime unavailable",
            )
            return
        try:
            request = OllamaRuntimeModelRequest.model_validate(params)
            result = await self._ollama_runtime_handler.inspect_model(request.runtime_name)
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32040,
                _safe_message(str(exc), limit=500),
            )

    async def _handle_local_model_operation_start(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> None:
        if self._ollama_runtime_handler is None:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32601,
                "Managed Ollama runtime unavailable",
            )
            return
        try:
            operation = OllamaRuntimeStartRequest.model_validate(params)

            async def _progress(payload: dict[str, Any]) -> None:
                await self._send_ws(
                    ws,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "local_model.progress",
                            "params": payload,
                        }
                    ),
                )

            async def _complete(payload: dict[str, Any]) -> None:
                await self._send_ws(
                    ws,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "local_model.completed",
                            "params": payload,
                        }
                    ),
                )

            status = await self._ollama_runtime_handler.start(
                operation,
                on_progress=_progress,
                on_complete=_complete,
            )
            await self._send_rpc_result(ws, msg_id, status.model_dump(mode="json"))
        except Exception as exc:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32040,
                _safe_message(str(exc), limit=500),
            )

    async def _handle_local_model_operation_status(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> None:
        if self._ollama_runtime_handler is None:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32601,
                "Managed Ollama runtime unavailable",
            )
            return
        operation_id = str(params.get("operation_id") or "")
        status = self._ollama_runtime_handler.operation_status(operation_id)
        if status is None:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32044,
                "Managed Ollama operation not found",
            )
            return
        await self._send_rpc_result(ws, msg_id, status.model_dump(mode="json"))

    async def _handle_local_model_operation_cancel(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
    ) -> None:
        if self._ollama_runtime_handler is None:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32601,
                "Managed Ollama runtime unavailable",
            )
            return
        operation_id = str(params.get("operation_id") or "")
        cancelled = await self._ollama_runtime_handler.cancel(operation_id)
        await self._send_rpc_result(
            ws,
            msg_id,
            {
                "acknowledged": cancelled,
                "rollback_guaranteed": False,
            },
        )

    async def _handle_llm_transcribe(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._inference_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Inference handler unavailable")
            return

        observer = executor_observer(params.get("backend_metadata"))
        try:
            encoding = str(params.get("audio_encoding", "hex"))
            audio_payload = str(params.get("audio_base64", ""))
            if encoding != "hex":
                raise ValueError("Unsupported audio encoding")
            audio_bytes = bytes.fromhex(audio_payload)
            request_kwargs = dict(params.get("request_kwargs") or {})
            result = await self._inference_handler.transcribe(
                audio_bytes=audio_bytes,
                mime_type=str(params.get("mime_type", "application/octet-stream")),
                filename=str(params.get("filename", "audio.bin")),
                model=str(params.get("model", "")),
                provider_preset=params.get("provider_preset"),
                supported_audio_mime_types=params.get("supported_audio_mime_types"),
                request_kwargs=request_kwargs,
                prompt=params.get("prompt"),
                language=params.get("language"),
                usage_binding=observer.binding if observer is not None else None,
                segments=params.get("segments") is True,
            )
            if observer is not None:
                result = observer.attach(result)
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            from cognis.providers.llm.errors import build_mid_stream_error_chunk
            from cognis.providers.llm.stt_segments import transcription_failure_details

            chunk = build_mid_stream_error_chunk(exc)
            details = transcription_failure_details(exc)
            if details:
                # Delivery evidence lets the controller tell a safe resend apart
                # from a request the provider may already have billed.
                chunk["response_error"]["details"] = details
            if observer is not None or details:
                await self._send_rpc_result(
                    ws, msg_id, observer.attach(chunk) if observer is not None else chunk
                )
                return
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_video(self, ws: Any, msg_id: str | None, params: dict[str, Any]) -> None:
        from cognis.executor.video import video_rpc

        observer = executor_observer(params.get("backend_metadata"))
        try:
            if self._inference_handler is None:
                raise ValueError("Inference handler unavailable")
            result = await video_rpc(params, usage_observer=observer)
            await self._send_rpc_result(
                ws,
                msg_id,
                observer.attach(result) if observer is not None else result,
            )
        except Exception:
            # No prompts, credential values, upstream bodies, or transfer tokens in RPC errors.
            if observer is not None:
                await self._send_rpc_result(
                    ws,
                    msg_id,
                    observer.attach(
                        {"error": "Video operation failed; submission may be uncertain"}
                    ),
                )
                return
            await self._send_rpc_error(
                ws, msg_id, -32000, "Video operation failed; submission may be uncertain"
            )

    async def _handle_llm_image_generate(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._inference_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Inference handler unavailable")
            return

        observer = executor_observer(params.get("backend_metadata"))
        try:
            request_kwargs = dict(params.get("request_kwargs") or {})
            result = await self._inference_handler.image_generate(
                prompt=str(params.get("prompt", "")),
                model=str(params.get("model", "")),
                strategy=str(params.get("strategy", "aimage_generation")),
                n=int(params.get("n", 1) or 1),
                size=params.get("size"),
                quality=params.get("quality"),
                response_format=str(params.get("response_format", "b64_json")),
                images=(
                    [ImageInput.model_validate(image) for image in params.get("images") or []]
                    if params.get("images") is not None
                    else None
                ),
                mask=(
                    ImageInput.model_validate(params["mask"])
                    if params.get("mask") is not None
                    else None
                ),
                request_kwargs=request_kwargs,
                usage_binding=observer.binding if observer is not None else None,
            )
            if observer is not None:
                result = observer.attach(result)
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            if observer is not None:
                from cognis.providers.llm.errors import build_mid_stream_error_chunk

                await self._send_rpc_result(
                    ws, msg_id, observer.attach(build_mid_stream_error_chunk(exc))
                )
                return
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_llm_synthesize(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._inference_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Inference handler unavailable")
            return

        observer = executor_observer(params.get("backend_metadata"))
        try:
            request_kwargs = dict(params.get("request_kwargs") or {})
            speed = params.get("speed", 1.0)
            if not isinstance(speed, int | float):
                speed = 1.0
            result = await self._inference_handler.synthesize(
                text=str(params.get("text", "")),
                voice=str(params.get("voice", "")),
                model=str(params.get("model", "")),
                provider_preset=params.get("provider_preset"),
                response_format=str(params.get("response_format", "mp3")),
                speed=float(speed),
                request_kwargs=request_kwargs,
                low_latency=bool(params.get("low_latency", False)),
                usage_binding=observer.binding if observer is not None else None,
            )
            if observer is not None:
                result = observer.attach(result)
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            if observer is not None:
                from cognis.providers.llm.errors import build_mid_stream_error_chunk

                await self._send_rpc_result(
                    ws, msg_id, observer.attach(build_mid_stream_error_chunk(exc))
                )
                return
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_channel_start(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._channel_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Channel handler unavailable")
            return
        try:
            await self._channel_handler.activate_notification_sender(
                str(params.get("account_id", "")), lambda payload: self._send_ws(ws, payload)
            )
            result = await self._channel_handler.start(
                account_id=params.get("account_id", ""),
                channel_type=params.get("channel_type", ""),
                config=params.get("config", {}),
                credentials=params.get("credentials", {}),
            )
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_channel_stop(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._channel_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Channel handler unavailable")
            return
        try:
            result = await self._channel_handler.stop(account_id=params.get("account_id", ""))
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_channel_send(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._channel_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Channel handler unavailable")
            return
        try:
            result = await self._channel_handler.send(
                account_id=params.get("account_id", ""),
                message=params.get("message", {}),
            )
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_channel_resolve_recipient(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._channel_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Channel handler unavailable")
            return
        if (
            not isinstance(params, dict)
            or not isinstance(params.get("account_id"), str)
            or not params["account_id"]
            or not isinstance(params.get("recipient"), dict)
            or not isinstance(params.get("resolution_key"), str)
            or not params["resolution_key"]
        ):
            await self._send_rpc_error(
                ws,
                msg_id,
                -32602,
                "Malformed channel recipient resolution request",
                data={
                    "code": "malformed_request",
                    "retryable": False,
                    "side_effect_certainty": "none",
                },
            )
            return
        try:
            result = await self._channel_handler.resolve_recipient(
                account_id=params["account_id"],
                recipient=params["recipient"],
                resolution_key=params["resolution_key"],
            )
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32000,
                "Recipient resolution failed",
                data={
                    "code": "resolution_failed",
                    "retryable": True,
                    "side_effect_certainty": _recipient_resolution_failure_certainty(params, exc),
                },
            )

    async def _handle_channel_fetch_media(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._channel_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Channel handler unavailable")
            return
        try:
            result = await self._channel_handler.fetch_media(
                account_id=params.get("account_id", ""),
                message=params.get("message", {}),
                attachment=params.get("attachment", {}),
                stt_supported_mime_types=params.get("stt_supported_mime_types"),
            )
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_channel_typing(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._channel_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Channel handler unavailable")
            return
        try:
            result = await self._channel_handler.send_typing(
                account_id=params.get("account_id", ""),
                chat_id=params.get("chat_id", ""),
            )
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_channel_mark_read(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._channel_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Channel handler unavailable")
            return
        try:
            result = await self._channel_handler.mark_read(
                account_id=params.get("account_id", ""),
                chat_id=params.get("chat_id", ""),
                message_id=params.get("message_id", ""),
            )
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _handle_channel_sync_profile(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        if self._channel_handler is None:
            await self._send_rpc_error(ws, msg_id, -32601, "Channel handler unavailable")
            return
        try:
            result = await self._channel_handler.sync_profile(
                account_id=params.get("account_id", ""),
                profile_data=params,
            )
            await self._send_rpc_result(ws, msg_id, result)
        except Exception as exc:
            await self._send_rpc_error(ws, msg_id, -32000, str(exc)[:500])

    async def _heartbeat_loop(self, ws: Any) -> None:
        while self._running:
            self._prune_unconfirmed_results()
            resource_snapshot = await self._refresh_resource_snapshot(force=False)
            params: dict[str, Any] = {
                "uptime_seconds": int(perf_counter() - self._started_at),
                "active_calls": len(self._active_calls),
                "configured": self._configured,
                "runtime_state": self._runtime_state,
                "config_version": self._config_version,
                "call_snapshot": self._build_call_snapshot(),
            }
            if resource_snapshot is not None:
                params["resource_snapshot"] = resource_snapshot
            await self._send_ws(
                ws,
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "executor.heartbeat",
                        "params": params,
                    }
                ),
            )
            await asyncio.sleep(_HEARTBEAT_INTERVAL)

    def _register_call(self, call_id: str, tool_name: str, *, turn_id: Any = None) -> None:
        now = datetime.now(UTC).isoformat()
        record: dict[str, Any] = {
            "call_id": call_id,
            "tool_name": tool_name,
            "started_at": now,
            "updated_at": now,
            "state": "running",
        }
        if isinstance(turn_id, str) and turn_id:
            record["turn_id"] = turn_id
        self._terminal_call_records.pop(call_id, None)
        self._call_records[call_id] = record
        self._accepted_call_ids.pop(call_id, None)
        self._accepted_call_ids[call_id] = None
        while len(self._accepted_call_ids) > _MAX_ACCEPTED_CALL_IDS:
            self._accepted_call_ids.popitem(last=False)
            self._accepted_call_ids_overflowed = True

    def _settle_call(
        self,
        call_id: str,
        state: str,
        *,
        result: dict[str, Any] | None = None,
    ) -> None:
        record = self._call_records.pop(call_id, None)
        if record is None:
            return
        now = datetime.now(UTC).isoformat()
        record["updated_at"] = now
        record["state"] = state
        record["terminal_at"] = now
        self._terminal_call_records[call_id] = record
        if result is not None:
            self._retain_call_result(call_id, result)
        self._prune_terminal_call_records(datetime.now(UTC))

    def _retain_call_result(self, call_id: str, result: dict[str, Any]) -> None:
        """Keep a terminal tool result fetchable across a reconnect.

        Retention is bounded by count and by bytes. Dropping a result is always
        safe: the accepted-call ledger still proves the call ran, so it can never
        be misreported as never executed.
        """

        self._drop_retained_result(call_id)
        self._prune_retained_results()
        size = _approximate_result_bytes(result)
        if size > _MAX_RETAINED_RESULT_BYTES:
            return
        self._completed_call_results[call_id] = dict(result)
        self._retained_result_bytes[call_id] = size
        self._retained_result_expiry[call_id] = monotonic() + _RETAINED_RESULT_TTL_SECONDS
        while self._completed_call_results and (
            len(self._completed_call_results) > _MAX_RETAINED_CALL_RESULTS
            or sum(self._retained_result_bytes.values()) > _MAX_RETAINED_RESULTS_TOTAL_BYTES
        ):
            evicted_id = next(iter(self._completed_call_results))
            self._drop_retained_result(evicted_id)

    def _drop_retained_result(self, call_id: str) -> None:
        """Remove one retained result and its accounting together."""

        self._completed_call_results.pop(call_id, None)
        self._retained_result_bytes.pop(call_id, None)
        self._retained_result_expiry.pop(call_id, None)

    def _prune_retained_results(self) -> None:
        """Expire retained results that outlived the reconnect window."""

        now = monotonic()
        for call_id, expires_at in tuple(self._retained_result_expiry.items()):
            if expires_at <= now:
                self._drop_retained_result(call_id)

    def _prune_terminal_call_records(self, now: datetime) -> None:
        cutoff = now.timestamp() - 600
        for call_id, record in tuple(self._terminal_call_records.items()):
            terminal_at = datetime.fromisoformat(record["terminal_at"]).timestamp()
            if terminal_at >= cutoff:
                break
            self._terminal_call_records.pop(call_id, None)
        while len(self._terminal_call_records) > 256:
            self._terminal_call_records.popitem(last=False)

    def _build_call_snapshot(self) -> dict[str, Any]:
        self._prune_terminal_call_records(datetime.now(UTC))
        # Snapshots are built on every heartbeat, which gives retained results a
        # real bounded lifetime even while the executor is otherwise idle.
        self._prune_retained_results()
        self._call_snapshot_seq += 1
        active_records = list(self._call_records.values())
        complete = len(active_records) <= EXECUTOR_CALL_SNAPSHOT_MAX_ACTIVE
        return {
            "schema_version": 1,
            "executor_instance_id": self.executor_instance_id,
            "snapshot_seq": self._call_snapshot_seq,
            "complete": complete,
            "active": [
                dict(record) for record in active_records[:EXECUTOR_CALL_SNAPSHOT_MAX_ACTIVE]
            ],
            "recent_terminal": [dict(record) for record in self._terminal_call_records.values()],
        }

    async def _current_capability_report(self) -> RuntimeCapabilityReport:
        if self._capability_report is not None:
            return self._capability_report
        # The probe runs `--version` subprocesses and PATH lookups.
        return await asyncio.to_thread(
            collect_runtime_capabilities,
            observed_tools=self._configured_tool_definitions,
            lsp_enabled=True,
            runtime_metadata=self._runtime_metadata,
        )

    def _build_ready_params(
        self,
        resource_snapshot: dict[str, Any] | None,
        capability_report: RuntimeCapabilityReport,
    ) -> dict[str, Any]:
        return {
            "message_transport": CHUNKED_JSON_PROTOCOL,
            "durable_tool_receipts": self._call_journal is not None,
            "binary_transfer_protocol": "http-binary-v1",
            "mcp_credential_binding_protocol": MCP_CREDENTIAL_BINDING_PROTOCOL,
            "program_result_protocol": PROGRAM_FULL_RESULTS_PROTOCOL,
            "program_environment_protocol": PROGRAM_ENVIRONMENTS_PROTOCOL,
            "background_shell_stop_protocol": BACKGROUND_SHELL_STOP_PROTOCOL,
            "stt_protocol": STT_SEGMENTS_PROTOCOL,
            "token": self.config.controller_token,
            "environment": _build_environment_payload(),
            "platform": _build_platform_payload(),
            "resource_snapshot": resource_snapshot,
            "call_snapshot": self._build_call_snapshot(),
            # Fast-resume evidence: when this process is still configured the
            # controller can skip the executor.configure round trip.
            "configured": self._configured,
            "config_version": self._config_version,
            "runtime_state": self._runtime_state,
            "mcp_credential_revisions": dict(self._mcp_credential_revisions),
            "observed_capabilities": capability_report.model_dump(mode="json"),
        }

    async def _transport_messages(
        self, ws: Any, receiver: JSONMessageReceiver
    ) -> AsyncIterator[str | bytes]:
        iterator = ws.__aiter__()
        while True:
            try:
                async with asyncio.timeout(receiver.receive_timeout):
                    raw_message = await anext(iterator)
            except StopAsyncIteration:
                return
            yield raw_message

    async def _refresh_resource_snapshot(
        self,
        *,
        force: bool,
        return_cached: bool = False,
    ) -> dict[str, Any] | None:
        now = perf_counter()
        runtime = ExecutorRuntimeResourceSnapshot(
            uptime_seconds=max(0, int(now - self._started_at)),
            active_calls=len(self._active_calls),
            configured=self._configured,
            state=self._runtime_state,
        )
        if (
            not force
            and self._resource_snapshot_collected_at is not None
            and now - self._resource_snapshot_collected_at < _RESOURCE_SNAPSHOT_INTERVAL_SECONDS
        ):
            if return_cached and self._resource_snapshot is not None:
                cached_snapshot = {
                    **self._resource_snapshot,
                    "runtime": runtime.model_dump(mode="json"),
                }
                self._resource_snapshot = cached_snapshot
                if self._runtime_metadata:
                    self._runtime_metadata["resource_snapshot"] = cached_snapshot
                    self._runtime_metadata["platform"] = _build_platform_payload()
                return cached_snapshot
            return None
        try:
            ollama_config = (
                self._ollama_runtime_handler.config
                if self._ollama_runtime_handler is not None
                else None
            )
            snapshot = await self._resource_collector.collect(
                runtime=runtime,
                ollama_endpoint=(
                    ollama_config.endpoint if ollama_config is not None else OLLAMA_MANAGED_ENDPOINT
                ),
                ollama_model_store_path=(
                    ollama_config.model_store_path if ollama_config is not None else None
                ),
            )
        except Exception:
            logger.debug("Failed to collect executor resource snapshot", exc_info=True)
            return None
        payload = snapshot.model_dump(mode="json", exclude={"freshness"})
        self._resource_snapshot = payload
        self._resource_snapshot_collected_at = now
        if self._runtime_metadata:
            self._runtime_metadata["resource_snapshot"] = payload
            self._runtime_metadata["platform"] = _build_platform_payload()
        return payload

    async def _start_mcp_clients(
        self, servers: list[MCPServerConfig], secrets: dict[str, str]
    ) -> dict[str, MCPClient]:
        clients: dict[str, MCPClient] = {}
        for server in servers:
            client = build_mcp_client(server, secrets)
            await client.connect()
            clients[runtime_mcp_server_key(server)] = client
        return clients

    async def _prepare_mcp_runtime(
        self, servers: list[MCPServerConfig], secrets: dict[str, str]
    ) -> tuple[dict[str, MCPClient], list[ToolDefinition], list[dict[str, Any]], list[str]]:
        _mcp_module()
        clients: dict[str, MCPClient] = {}
        discovered: list[ToolDefinition] = []
        statuses: list[dict[str, Any]] = []
        warnings: list[str] = []
        for server in servers:
            logger.info(
                "MCP: starting server %s (command=%s, transport=%s)",
                server.name,
                server.command,
                server.transport,
            )
            logger.debug(
                "MCP: server %s full config: args=%s, env_keys=%s, header_keys=%s, timeout=%ds",
                server.name,
                server.args,
                sorted(server.env.keys()) if server.env else [],
                sorted(server.headers.keys()) if server.headers else [],
                server.timeout_seconds,
            )
            client = build_mcp_client(server, secrets)
            try:
                await client.connect()
                tools = await client.list_tools()
            except MCPClientError as exc:
                logger.warning(
                    "MCP: server %s failed during %s (%s, timed_out=%s)",
                    server.name,
                    exc.phase,
                    exc.error_class,
                    exc.timed_out,
                )
                if exc.safe_stderr:
                    logger.warning("MCP: server %s stderr: %s", server.name, exc.safe_stderr)
                await self._close_failed_mcp_client(client, server.name)
                statuses.append(
                    {
                        "server_id": server.server_id,
                        "name": server.name,
                        "phase": exc.phase,
                        "status": "failed",
                        "error_class": exc.error_class,
                        "timed_out": exc.timed_out,
                        "message": str(exc),
                        "stderr_summary": exc.safe_stderr,
                        "auth_error": exc.auth_error,
                        "authorization_required": exc.authorization_required,
                        "status_code": exc.status_code,
                        "www_authenticate": exc.www_authenticate,
                        "authorization_challenge": exc.authorization_challenge,
                    }
                )
                if exc.authorization_required:
                    warnings.append(
                        f"MCP server {server.name} requires authorization during {exc.phase}."
                    )
                else:
                    warnings.append(f"MCP server {server.name} failed during {exc.phase}.")
                continue
            except BaseException as exc:
                if _should_reraise_isolated_exception(exc):
                    await self._close_failed_mcp_client(client, server.name)
                    await self._close_clients(clients, suppress_cancelled=True)
                    raise
                logger.warning(
                    "MCP: server %s failed with isolated initialization error: %s",
                    server.name,
                    _safe_base_exception_message(exc),
                    exc_info=True,
                )
                await self._close_failed_mcp_client(client, server.name)
                statuses.append(
                    {
                        "server_id": server.server_id,
                        "name": server.name,
                        "phase": "initialize",
                        "status": "failed",
                        "error_class": exc.__class__.__name__.lower(),
                        "timed_out": False,
                        "message": _safe_base_exception_message(exc),
                    }
                )
                warnings.append(f"MCP server {server.name} failed to initialize.")
                continue
            logger.info(
                "MCP: server %s ready (%d tool(s) discovered)",
                server.name,
                len(tools),
            )
            clients[runtime_mcp_server_key(server)] = client
            statuses.append(
                {
                    "server_id": server.server_id,
                    "name": server.name,
                    "phase": "ready",
                    "status": "ready",
                    "tool_count": len(tools),
                }
            )
            discovered.extend(
                mcp_tools_to_definitions(
                    server.name,
                    tools,
                    timeout_seconds=server.timeout_seconds,
                    server_id=server.server_id,
                )
            )
        return clients, discovered, statuses, warnings

    async def _close_failed_mcp_client(self, client: MCPClient, server_name: str) -> None:
        """Best-effort MCP cleanup that cannot abort executor configuration."""

        try:
            await client.close(suppress_cancelled=True)
        except BaseException as exc:
            logger.debug(
                "MCP: server %s cleanup failed after initialization error: %s",
                server_name,
                type(exc).__name__,
            )

    async def _discover_mcp_tools(self, servers: list[MCPServerConfig]) -> list[ToolDefinition]:
        discovered: list[ToolDefinition] = []
        for server in servers:
            tools = await self._mcp_clients[runtime_mcp_server_key(server)].list_tools()
            discovered.extend(
                mcp_tools_to_definitions(
                    server.name,
                    tools,
                    timeout_seconds=server.timeout_seconds,
                    server_id=server.server_id,
                )
            )
        return discovered

    def _build_mcp_handler(self, tool: ToolDefinition) -> Any:
        async def _handler(arguments: dict[str, Any], context: Any) -> Any:
            server_key = runtime_mcp_server_key(tool.source)
            client = self._mcp_clients[server_key]
            revision = self._mcp_credential_revisions.get(str(tool.source.server_id))
            if (
                isinstance(revision, dict)
                and str(revision.get("token_id", "")).startswith("credential:")
                and context.runtime_metadata.get("mcp_binding_revision") != revision
            ):
                return ToolResult(
                    output="MCP credential binding changed or is unauthorized; reconfigure the executor before retrying.",
                    is_error=True,
                    metadata={"code": "mcp_credential_revision_mismatch"},
                )
            raw_tool_name = tool.source.raw_tool_name or tool.name
            self._mcp_client_active_calls[server_key] = (
                self._mcp_client_active_calls.get(server_key, 0) + 1
            )
            try:
                return await client.call_tool(raw_tool_name, arguments)
            finally:
                remaining = self._mcp_client_active_calls.get(server_key, 1) - 1
                if remaining > 0:
                    self._mcp_client_active_calls[server_key] = remaining
                else:
                    self._mcp_client_active_calls.pop(server_key, None)

        return _handler

    async def _close_mcp_clients(self) -> None:
        await self._close_clients(self._mcp_clients, suppress_cancelled=True)
        self._mcp_clients = {}

    async def _close_clients(
        self, clients: dict[str, MCPClient], *, suppress_cancelled: bool = False
    ) -> None:
        for client in clients.values():
            try:
                await client.close(suppress_cancelled=suppress_cancelled)
            except asyncio.CancelledError:
                if not suppress_cancelled:
                    raise
                logger.debug("MCP client close cancelled; suppressed during stale client teardown")
            except BaseException as exc:
                # Catches Exception, BaseExceptionGroup (Python 3.11+ / anyio
                # exceptiongroup backport), and other BaseException subclasses
                # raised by anyio cross-task cancel-scope teardown.  We must
                # not let these propagate: they would bypass run()'s except
                # Exception handler and cause the executor to exit.
                # Re-raise process-level signals so shutdown is never blocked.
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                logger.debug(
                    "MCP client close raised; suppressed during stale client teardown",
                    exc_info=True,
                )

    def _public_runtime_metadata(self) -> dict[str, Any]:
        metadata = dict(self._runtime_metadata)
        metadata.pop("web_secrets", None)
        metadata.pop("skill_manifests", None)
        metadata.pop(BROWSER_MANAGER_KEY, None)
        metadata.pop(LSP_MANAGER_KEY, None)
        metadata.pop(SHELL_MANAGER_KEY, None)
        metadata.pop("background_shell_completion_callback", None)
        metadata.pop(_FILE_FRESHNESS_KEY, None)
        return metadata

    async def _handle_oauth_loopback_start(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        ttl_seconds = _coerce_bounded_int(
            params.get("ttl_seconds"),
            default=_OAUTH_LOOPBACK_DEFAULT_TTL_SECONDS,
            minimum=1,
            maximum=_OAUTH_LOOPBACK_MAX_TTL_SECONDS,
        )
        callback_path = str(params.get("callback_path") or _OAUTH_LOOPBACK_CALLBACK_PATH)
        if not callback_path.startswith("/") or "?" in callback_path or "#" in callback_path:
            await self._send_rpc_error(ws, msg_id, -32602, "Invalid OAuth callback path")
            return
        expected_state = str(params.get("state") or "")
        if not expected_state:
            await self._send_rpc_error(ws, msg_id, -32602, "OAuth state is required")
            return

        listener_id = f"oauthlb_{uuid.uuid4().hex[:16]}"

        async def _handle_client(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            await self._handle_oauth_loopback_http_request(
                ws=ws,
                listener_id=listener_id,
                expected_state=expected_state,
                callback_path=callback_path,
                reader=reader,
                writer=writer,
            )

        try:
            server = await asyncio.start_server(_handle_client, "127.0.0.1", 0)
        except OSError as exc:
            await self._send_rpc_error(
                ws,
                msg_id,
                -32060,
                f"Failed to start OAuth loopback listener: {_safe_message(str(exc))}",
            )
            return

        sockets: list[Any] = list(server.sockets or [])
        if not sockets:
            server.close()
            await server.wait_closed()
            await self._send_rpc_error(ws, msg_id, -32060, "OAuth loopback listener has no socket")
            return
        port = int(sockets[0].getsockname()[1])
        redirect_uri = f"http://127.0.0.1:{port}{callback_path}"
        expires_at = datetime.now(UTC).timestamp() + ttl_seconds
        cleanup_task = asyncio.create_task(
            self._expire_oauth_loopback_listener(listener_id, ttl_seconds),
            name=f"oauth-loopback-expire-{listener_id}",
        )
        self._oauth_loopback_listeners[listener_id] = {
            "server": server,
            "cleanup_task": cleanup_task,
            "redirect_uri": redirect_uri,
        }
        await self._send_rpc_result(
            ws,
            msg_id,
            {
                "listener_id": listener_id,
                "redirect_uri": redirect_uri,
                "expires_at": datetime.fromtimestamp(expires_at, UTC).isoformat(),
            },
        )

    async def _handle_oauth_loopback_stop(
        self, ws: Any, msg_id: str | None, params: dict[str, Any]
    ) -> None:
        listener_id = str(params.get("listener_id") or "")
        stopped = await self._close_oauth_loopback_listener(listener_id)
        await self._send_rpc_result(ws, msg_id, {"stopped": stopped})

    async def _handle_oauth_loopback_http_request(
        self,
        *,
        ws: Any,
        listener_id: str,
        expected_state: str,
        callback_path: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        status = "400 Bad Request"
        body = "MCP OAuth callback failed."
        notify_payload: dict[str, Any] | None = None
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            line = request_line.decode("latin-1", errors="replace").strip()
            parts = line.split(" ", 2)
            method = parts[0] if len(parts) >= 1 else ""
            target = parts[1] if len(parts) >= 2 else ""
            while True:
                header_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if header_line in {b"\r\n", b"\n", b""}:
                    break
            parsed = urlsplit(target)
            query = parse_qs(parsed.query, keep_blank_values=True)
            state = query.get("state", [""])[0]
            code = query.get("code", [""])[0]
            error = query.get("error", [""])[0]
            error_description = query.get("error_description", [""])[0]
            listener = self._oauth_loopback_listeners.get(listener_id)
            redirect_uri = str(listener.get("redirect_uri") if listener else "")
            if method != "GET" or parsed.path != callback_path:
                body = "Invalid MCP OAuth callback path."
            elif state != expected_state:
                body = "Invalid MCP OAuth state."
            elif not code and not error:
                body = "MCP OAuth callback is missing code or error."
            else:
                if error:
                    body = f"MCP authorization failed: {error_description or error}"
                else:
                    status = "200 OK"
                    body = "MCP OAuth callback received. You can close this window."
                notify_payload = {
                    "listener_id": listener_id,
                    "redirect_uri": redirect_uri,
                    "state": state,
                    "code": code,
                    "error": error or None,
                    "error_description": error_description or None,
                }
        except Exception:
            logger.warning(
                "executor: failed to handle OAuth loopback callback",
                extra={"extra_data": {"listener_id": listener_id}},
                exc_info=True,
            )
        finally:
            escaped_body = body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            content = (f"<!doctype html><html><body><h1>{escaped_body}</h1></body></html>").encode()
            writer.write(
                (
                    f"HTTP/1.1 {status}\r\n"
                    "Content-Type: text/html; charset=utf-8\r\n"
                    f"Content-Length: {len(content)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
                + content
            )
            with contextlib.suppress(Exception):
                await writer.drain()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        if notify_payload is not None:
            await self._send_ws(
                ws,
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "oauth.loopback_callback",
                        "params": notify_payload,
                    }
                ),
            )
            await self._close_oauth_loopback_listener(listener_id)

    async def _expire_oauth_loopback_listener(self, listener_id: str, ttl_seconds: int) -> None:
        try:
            await asyncio.sleep(ttl_seconds)
            await self._close_oauth_loopback_listener(listener_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "executor: failed to expire OAuth loopback listener",
                extra={"extra_data": {"listener_id": listener_id}},
                exc_info=True,
            )

    async def _close_oauth_loopback_listener(self, listener_id: str) -> bool:
        if not listener_id:
            return False
        listener = self._oauth_loopback_listeners.pop(listener_id, None)
        if listener is None:
            return False
        cleanup_task = listener.get("cleanup_task")
        if isinstance(cleanup_task, asyncio.Task) and cleanup_task is not asyncio.current_task():
            cleanup_task.cancel()
        server = listener.get("server")
        if server is not None:
            server.close()
            await server.wait_closed()
        return True

    async def _close_oauth_loopback_listeners(self) -> None:
        for listener_id in list(self._oauth_loopback_listeners):
            await self._close_oauth_loopback_listener(listener_id)

    async def _call_controller_program_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        """Await one reverse RPC while the executor message loop stays live."""
        ws = self._current_ws
        if ws is None or id(ws) in self._retired_sender_ids:
            raise ConnectionError(
                "No validated controller connection is available for program RPC."
            )
        request_id = uuid.uuid4().hex
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_program_rpcs[request_id] = future
        self._program_rpc_waiters[request_id] = _ProgramRPCWaiter(
            future=future,
            connection_id=id(ws),
            program_id=str(params.get("program_id") or ""),
            execution_id=str(params.get("execution_id") or ""),
            sequence=int(params.get("sequence") or 0),
        )
        try:
            await self._send_ws(
                ws,
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "program.tool_call",
                        "params": params,
                        "id": request_id,
                    }
                ),
            )
            return await self._wait_program_rpc(self._program_rpc_waiters[request_id])
        except (asyncio.CancelledError, TimeoutError):
            cancel_task = asyncio.create_task(
                self._send_ws(
                    ws,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "program.tool_cancel",
                            "params": {
                                "request_id": request_id,
                                "program_id": params.get("program_id"),
                                "execution_id": params.get("execution_id"),
                                "sequence": params.get("sequence"),
                            },
                        }
                    ),
                )
            )
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(cancel_task)
            if not future.done():
                future.cancel()
            raise
        finally:
            self._pending_program_rpcs.pop(request_id, None)
            self._program_rpc_waiters.pop(request_id, None)
            if not future.done():
                future.cancel()

    async def _wait_program_rpc(self, waiter: _ProgramRPCWaiter) -> dict[str, Any]:
        """Wait on active RPC time; approval waits use their own controller deadline."""
        while True:
            if waiter.future.done():
                return await waiter.future
            waiter.changed.clear()
            timeout = waiter.remaining_timeout()
            if timeout == 0:
                raise TimeoutError("Program child tool call timed out")
            status_changed = asyncio.create_task(waiter.changed.wait())
            try:
                waiting: set[asyncio.Future[Any]] = {
                    cast(asyncio.Future[Any], waiter.future),
                    status_changed,
                }
                done, _pending = await asyncio.wait(
                    waiting,
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not status_changed.done():
                    status_changed.cancel()
                await asyncio.gather(status_changed, return_exceptions=True)
            if waiter.future in done:
                return await waiter.future
            if not done:
                raise TimeoutError("Program child tool call timed out")

    def _fail_program_rpcs_for_connection(self, ws: Any) -> None:
        for request_id, waiter in tuple(self._program_rpc_waiters.items()):
            if waiter.connection_id != id(ws):
                continue
            waiter.disconnected = True
            waiter.changed.set()
            future = self._pending_program_rpcs.get(request_id)
            if future is not None and not future.done():
                future.set_exception(ConnectionError("Controller connection closed"))

    async def _send_tool_execution_result(
        self,
        ws: Any,
        msg_id: str | None,
        params: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        """Send a result the handler produced without running the tool."""
        await self._deliver_result(ws, msg_id, str(params["call_id"]), result, params)

    async def _send_rpc_result(self, ws: Any, msg_id: str | None, result: dict[str, Any]) -> int:
        """Send a result frame and return its size in bytes (ASCII-only JSON)."""
        if msg_id is None:
            return 0
        frame = {"jsonrpc": "2.0", "result": result, "id": msg_id}
        dedup = self._unary_dedup_requests.pop(str(msg_id), None)
        if dedup is not None:
            self._unary_dedup.put(dedup[0], dedup[1], frame)
        payload = json.dumps(frame)
        await self._send_ws(ws, payload)
        return len(payload)

    async def _replay_unary_future(
        self, ws: Any, msg_id: str | None, future: asyncio.Future[dict[str, Any]]
    ) -> None:
        """Reply to a reconnect duplicate when the original unary call finishes."""

        if msg_id is None:
            return
        try:
            frame = dict(await asyncio.shield(future))
        except asyncio.CancelledError:
            return
        frame["id"] = msg_id
        await self._send_ws(ws, json.dumps(frame, separators=(",", ":")))

    async def _send_rpc_error(
        self,
        ws: Any,
        msg_id: str | None,
        code: int,
        message: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> None:
        if msg_id is None:
            return
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        frame = {"jsonrpc": "2.0", "error": error, "id": msg_id}
        dedup = self._unary_dedup_requests.pop(str(msg_id), None)
        if dedup is not None:
            self._unary_dedup.put(dedup[0], dedup[1], frame)
        await self._send_ws(ws, json.dumps(frame))

    async def _send_ws(self, ws: Any, payload: str) -> None:
        sender = self._connection_senders.get(id(ws))
        if sender is None:
            if id(ws) in self._retired_sender_ids:
                raise RuntimeError("executor connection sender retired")
            sender = _ConnectionSender(ws)
            self._connection_senders[id(ws)] = sender
        try:
            await sender.send(payload)
        except ConnectionClosed:
            logger.debug("Skipping websocket send because connection is closed")
            raise


def _approximate_result_bytes(result: dict[str, Any]) -> int:
    """Return the encoded size of a complete tool result payload in bytes.

    The whole payload is measured, including nested attachment structures, so
    retention ceilings reflect real memory rather than character counts.
    """

    try:
        # No coercion fallback: a payload that cannot be serialized exactly is
        # treated as oversized and dropped rather than silently undercounted.
        return len(json.dumps(result).encode("utf-8"))
    except Exception:
        return _MAX_RETAINED_RESULT_BYTES + 1


def _normalize_result(raw: Any, duration_ms: int) -> ToolResult:
    if isinstance(raw, ToolResult):
        return raw.model_copy(update={"duration_ms": raw.duration_ms or duration_ms})
    if isinstance(raw, (dict, list)):
        output = json.dumps(raw, sort_keys=True, default=str)
    elif isinstance(raw, str):
        output = raw
    else:
        output = str(raw)
    return ToolResult(output=output, duration_ms=duration_ms)


def _recipient_resolution_failure_certainty(
    params: Any,
    exc: Exception,
) -> str:
    """Keep explicit certainty and otherwise account for authorized creation."""
    explicit = getattr(exc, "side_effect_certainty", None)
    if isinstance(explicit, str) and explicit in {"none", "uncertain", "known"}:
        return explicit
    recipient = params.get("recipient") if isinstance(params, dict) else None
    allow_creation = isinstance(recipient, dict) and recipient.get("allow_creation") is True
    return "uncertain" if allow_creation else "none"
