"""Supervised persistent IPython kernels for controller-governed programs.

Python in this runtime is not a sandbox. The kernel inherits the executor
process's filesystem, credentials, and network reach. Cognis tool calls use a
private Unix socket solely to return through the controller's normal router.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import shutil
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jupyter_client.kernelspec import KernelSpecManager
from jupyter_client.manager import AsyncKernelManager
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from cognis import json_codec
from cognis.executor.skill_python import (
    PROGRAM_KERNEL_NAME,
    ProgramEnvironmentError,
    invalidate_program_environment,
    prepare_program_environment,
)
from cognis.guardrails_redaction import (
    SecretStreamRedactor,
    contains_secret_value,
    redact_secret_text,
    redact_secret_values,
)
from cognis.json_schema import offline_draft202012_validator
from cognis.models.program import (
    PROGRAM_ENVIRONMENT_PREPARE_SECONDS,
    PROGRAM_INPUT_BUDGET_BYTES,
    ProgramExecutionRequest,
    ProgramResult,
    ProgramToolCall,
    ProgramToolLookup,
    ProgramToolValue,
    encode_program_value,
)
from cognis.tools.executor.definitions import (
    PYTHON_EXECUTE_DEFAULT_WALL_SECONDS,
    PYTHON_EXECUTE_MAX_WALL_SECONDS,
)

logger = logging.getLogger(__name__)

_DEFAULT_CALLS = 50
_MAX_CALLS = 200
_DEFAULT_CONCURRENCY = 4
_INLINE_PREVIEW_BYTES = 32 * 1024
_MIB = 1024 * 1024
# What returns to the model: the emitted value plus captured stdout/stderr.
_DEFAULT_OUTPUT_BYTES = _MIB
_MAX_OUTPUT_BYTES = _MIB
_DEFAULT_IDLE_TTL_SECONDS = 60 * 60
_DEFAULT_MAX_KERNELS = 32
_MAX_PENDING_CHILD_CALLS = 8
_INTERRUPT_GRACE_SECONDS = 2.0
# Slack for the JSON envelope of one kernel socket line around its payload.
_IPC_ENVELOPE_BYTES = 64 * 1024
# Kernel requests (calls, lookups, emit) stay small; an emit beyond the output
# budget is reported by size instead of being sent.
_MAX_KERNEL_REQUEST_BYTES = _MAX_OUTPUT_BYTES + _IPC_ENVELOPE_BYTES
# One response line to the kernel carries at most one budgeted nested result.
_MAX_KERNEL_RESPONSE_BYTES = PROGRAM_INPUT_BUDGET_BYTES + _IPC_ENVELOPE_BYTES
_MAX_CHILD_REFERENCES = 128
_TERMINAL_SCOPE_REASONS = frozenset(
    {"conversation_terminal", "task_terminal", "workflow_terminal", "scope_terminal"}
)
# Never overridden by a program tool's secret environment.
_RESERVED_KERNEL_ENV = frozenset(
    {"PATH", "HOME", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "LD_PRELOAD", "LD_LIBRARY_PATH"}
)
# A dependency environment's kernel must not see the executor's own packages.
_ENVIRONMENT_KERNEL_UNSET = frozenset({"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"})

ToolCallHandler = Callable[[ProgramToolCall | ProgramToolLookup], Awaitable[ProgramToolValue]]
OutputCallback = Callable[[str, str], Awaitable[None]]


class ProgramRuntimeError(RuntimeError):
    """Sanitized runtime protocol or state error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        outcome_certainty: str = "known",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.outcome_certainty = outcome_certainty


@dataclass(slots=True)
class _ExecutionState:
    request: ProgramExecutionRequest
    handler: ToolCallHandler
    kernel_generation: int
    max_calls: int
    max_concurrency: int
    output_budget: int
    admitted: int = 0
    completed: int = 0
    failed: int = 0
    output_bytes: int = 0
    input_bytes: int = 0
    child_call_references: list[str] = field(default_factory=list)
    child_call_overflow: bool = False
    sequence_ids: dict[int, str] = field(default_factory=dict)
    semaphore: asyncio.Semaphore = field(init=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    admission_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_calls: int = 0
    pending_calls: int = 0
    emitted: Any = None
    emit_count: int = 0
    active_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    failed_error: ProgramRuntimeError | None = None
    uncertain: bool = False
    # (tool_id, schema_hash) of read-only tools, from the controller's own
    # descriptor answers in this execution; the kernel cannot add to it.
    read_only_tools: set[tuple[str, str]] = field(default_factory=set)
    awaiting_approvals: set[int] = field(default_factory=set)
    pause_started: float | None = None
    paused_seconds: float = 0.0
    status_changed: asyncio.Event = field(default_factory=asyncio.Event)
    wall_started_at: float | None = None
    wall_paused_before: float = 0.0
    # Values of the program tool's secret environment; never leave the executor.
    secrets: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.semaphore = asyncio.Semaphore(self.max_concurrency)

    def reference(self, call_id: str | None) -> None:
        if not call_id:
            return
        if len(self.child_call_references) < _MAX_CHILD_REFERENCES:
            self.child_call_references.append(call_id)
        else:
            self.child_call_overflow = True

    def fail(self, error: ProgramRuntimeError) -> ProgramRuntimeError:
        """Record ``error`` as the run's failure unless an earlier one caused it.

        Later consequences such as tasks left pending at the cell boundary must
        not replace the first failure. Unknown nested outcomes are assigned
        directly and always take precedence.
        """
        if self.failed_error is None:
            self.failed_error = error
        return error

    def output_budget_error(self) -> ProgramRuntimeError:
        return ProgramRuntimeError(
            "budget_exceeded",
            f"Program output exceeded its {_size_label(self.output_budget)} output budget "
            "(emitted value plus printed output).",
        )

    def input_budget_error(self) -> ProgramRuntimeError:
        return ProgramRuntimeError(
            "budget_exceeded",
            f"Nested tool results exceeded the {_size_label(PROGRAM_INPUT_BUDGET_BYTES)} input budget "
            "of this program run.",
        )


@dataclass(slots=True)
class _KernelSession:
    scope_id: str
    generation: int
    manager: AsyncKernelManager
    client: Any
    kernel_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)
    alive: bool = True
    socket_path: str | None = None
    socket_server: asyncio.AbstractServer | None = None
    current: _ExecutionState | None = None
    ipc_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    temporary_directory: str | None = None
    ipc_token: str | None = None
    busy: bool = False


def _bounded_limit(requested: int | None, default: int, ceiling: int) -> int:
    if requested is None:
        return default
    return max(1, min(requested, ceiling))


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _size_label(size: int) -> str:
    return f"{size // _MIB} MiB" if size % _MIB == 0 else f"{size}-byte"


def _ipc_line(value: Any) -> bytes:
    """Encode one kernel socket response as compact UTF-8 JSON, without its newline."""
    return json_codec.encode(value)


def _bootstrap_code(socket_path: str, token: str) -> str:
    """Install the small async API in the kernel namespace."""
    return f"""
import asyncio as _ptc_asyncio
import json as _ptc_json
import os as _ptc_os
import inspect as _ptc_inspect
import hashlib as _ptc_hashlib
import typing as _ptc_typing
import keyword as _ptc_keyword

_ptc_socket_path = {socket_path!r}
_ptc_token = {token!r}
_ptc_sequence = 0
_ptc_tools = {{}}
_ptc_aliases = {{}}
_ptc_inputs = {{}}
_ptc_managed_tasks = set()
_ptc_current = {{"program_id": "", "execution_id": "", "generation": 0, "output_bytes": 0}}

class ToolExecutionError(RuntimeError):
    def __init__(self, value):
        self.value = value
        self.outcome_certainty = value.get("outcome_certainty", "known")
        super().__init__(value.get("text") or "Cognis tool call failed")

class ToolValue:
    def __init__(self, value):
        self.data = value.get("data")
        self.text = value.get("text", "")
        self.format = value.get("format", "text")
        self.call_id = value.get("call_id")
        self.attachments = value.get("attachments", [])
        self.truncated = value.get("truncated", False)
        self.recovery_reference = value.get("recovery_reference")
        self.is_error = value.get("is_error", False)
        self.outcome_certainty = value.get("outcome_certainty", "known")
        self.trust = value.get("trust")
    def __repr__(self):
        return f"ToolValue(format={{self.format!r}}, call_id={{self.call_id!r}}, truncated={{self.truncated!r}}, trust={{self.trust!r}})"

def _ptc_next_sequence():
    global _ptc_sequence
    _ptc_sequence += 1
    return _ptc_sequence

class _ToolStub:
    def __init__(self, descriptor):
        self.descriptor = descriptor
        self.__name__ = descriptor["alias"]
        self.__doc__ = descriptor.get("description", "")
        self.__signature__ = _ptc_signature(descriptor.get("input_schema") or {{}})
    async def __call__(self, **arguments):
        # The lookup (once per execution) only lets the runtime classify a
        # wrapper kept from an earlier cell; a failed lookup leaves it
        # unclassified. The call keeps its bound contract, which the controller
        # rejects if the tool changed or left the plan.
        try:
            await cognis.tools.describe(self.descriptor["tool_id"])
        except Exception:
            pass
        return await _ptc_request({{
            "kind": "tool_call",
            "sequence": _ptc_next_sequence(),
            "tool_id": self.descriptor["tool_id"],
            "schema_hash": self.descriptor["schema_hash"],
            "arguments": arguments,
        }})

class _LazyToolStub:
    # Resolves its descriptor through the controller at call time, so a
    # retained wrapper always uses the current execution's plan.
    def __init__(self, key):
        self._key = key
        self.__name__ = key
    async def __call__(self, **arguments):
        descriptor = await cognis.tools.describe(self._key)
        return await _ToolStub(descriptor)(**arguments)

def _ptc_signature(schema):
    props = schema.get("properties", {{}})
    required = set(schema.get("required", []))
    parameters = []
    for name, spec in props.items():
        if not name.isidentifier() or name.startswith("_") or _ptc_keyword.iskeyword(name):
            continue
        default = _ptc_inspect.Parameter.empty if name in required else None
        parameters.append(_ptc_inspect.Parameter(name, _ptc_inspect.Parameter.KEYWORD_ONLY, default=default))
    return _ptc_inspect.Signature(parameters)

async def _ptc_request(payload):
    reader, writer = await _ptc_asyncio.open_unix_connection(_ptc_socket_path, limit={_MAX_KERNEL_RESPONSE_BYTES})
    try:
        message = {{
            "token": _ptc_token,
            "program_id": _ptc_current["program_id"],
            "execution_id": _ptc_current["execution_id"],
            "kernel_generation": _ptc_current["generation"],
            **payload,
        }}
        writer.write(_ptc_json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\\n")
        await writer.drain()
        line = await reader.readline()
        if not line:
            raise RuntimeError("Cognis program service disconnected")
        result = _ptc_json.loads(line)
        if not isinstance(result, dict):
            raise RuntimeError("Invalid Cognis program response")
        if result.get("is_error"):
            raise ToolExecutionError(result)
        if result.get("kind") in ("emit_ack", "cell_tasks_ack"):
            return None
        return ToolValue(result)
    finally:
        writer.close()
        await writer.wait_closed()

_ptc_lookup_sequence = 0

async def _ptc_lookup(operation, query, limit):
    # Lookups are read-only and never deduplicated, so they use their own
    # counter and leave tool-call sequences dense.
    global _ptc_lookup_sequence
    _ptc_lookup_sequence += 1
    value = await _ptc_request({{
        "kind": "tool_lookup",
        "sequence": _ptc_lookup_sequence,
        "operation": operation,
        "query": query,
        "limit": limit,
    }})
    return value.data

class _ToolNamespace:
    async def search(self, query, limit=10):
        bounded = max(1, min(int(limit), 50))
        # Summaries without schemas; describe() returns one full descriptor.
        summaries = await _ptc_lookup("search", str(query), bounded) or []
        return [dict(summary) for summary in summaries]
    async def describe(self, tool_id):
        key = str(tool_id)
        for descriptor in _ptc_aliases.values():
            if key in (descriptor["tool_id"], descriptor["alias"], descriptor["name"]):
                return dict(descriptor)
        descriptor = await _ptc_lookup("describe", key, 1)
        if not descriptor:
            raise KeyError("Tool is not in this execution plan")
        _ptc_aliases[descriptor["alias"]] = descriptor
        return dict(descriptor)
    def load(self, descriptor):
        if isinstance(descriptor, dict) and descriptor.get("tool_id") and descriptor.get("schema_hash"):
            return _ToolStub(descriptor)
        tool_id = descriptor.get("tool_id") if isinstance(descriptor, dict) else descriptor
        if not isinstance(tool_id, str) or not tool_id:
            raise KeyError("Tool is not in this execution plan")
        return _LazyToolStub(tool_id)
    def __getattr__(self, alias):
        if alias.startswith("_"):
            raise AttributeError(alias)
        stub = _ptc_tools.get(alias)
        if stub is None:
            stub = _LazyToolStub(alias)
            _ptc_tools[alias] = stub
        return stub

class _Cognis:
    tools = _ToolNamespace()
    async def emit(self, value):
        # A value over the output budget is reported by size: it fails that
        # budget instead of overrunning the bounded request channel.
        size = len(_ptc_json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        if size > _ptc_current["output_bytes"]:
            await _ptc_request({{"kind": "emit", "value_bytes": size}})
        else:
            await _ptc_request({{"kind": "emit", "value": value}})
    def create_task(self, coro, *, name=None):
        task = _ptc_asyncio.create_task(coro, name=name)
        _ptc_managed_tasks.add(task)
        return task

import importlib.abc as _ptc_importlib_abc
import importlib.util as _ptc_importlib_util
import linecache as _ptc_linecache
import sys as _ptc_sys

class _PtcSkillModules(_ptc_importlib_abc.MetaPathFinder, _ptc_importlib_abc.Loader):
    # Serves a program tool's helper modules from memory; nothing is staged on disk.
    def __init__(self, modules):
        self.modules = modules
    def find_spec(self, fullname, path=None, target=None):
        entry = self.modules.get(fullname)
        if entry is not None:
            return _ptc_importlib_util.spec_from_loader(
                fullname, self, origin="cognis-skill/" + entry[0],
                is_package=entry[0].endswith("__init__.py"),
            )
        if any(name.startswith(fullname + ".") for name in self.modules):
            return _ptc_importlib_util.spec_from_loader(fullname, self, is_package=True)
        return None
    def create_module(self, spec):
        return None
    def exec_module(self, module):
        entry = self.modules.get(module.__name__)
        if entry is None:
            return
        filename = "cognis-skill/" + entry[0]
        module.__file__ = filename
        _ptc_linecache.cache[filename] = (len(entry[1]), None, entry[1].splitlines(True), filename)
        exec(compile(entry[1], filename, "exec"), module.__dict__)

def _ptc_install_modules(modules):
    _ptc_sys.meta_path.insert(0, _PtcSkillModules(modules))

cognis = _Cognis()
inputs = {{}}
"""


def _configured_state_ledger_path() -> Path:
    configured_path = os.environ.get("COGNIS_PTC_STATE_PATH")
    return Path(configured_path or str(Path.home() / ".cognis" / "program_runtime_state.json"))


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = int(raw)
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


async def _settle_under_lock(teardown: Awaitable[Any]) -> None:
    """Finish kernel teardown before the caller can release the runtime lock.

    A cancelled caller would otherwise unwind its lock while the kernel is marked
    dead but still registered, letting terminate_scope or reset race the ledger.
    """
    task = asyncio.ensure_future(teardown)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(task)
        raise


def executor_state_ledger_path(executor_id: str) -> Path:
    """Return a stable, non-identifying sibling ledger path for one executor."""
    if not executor_id.strip():
        raise ValueError("Program runtime executor identity must not be empty")

    base_path = _configured_state_ledger_path()
    if not base_path.name or (base_path.exists() and base_path.is_dir()):
        raise ValueError("COGNIS_PTC_STATE_PATH must name a ledger file")

    identity_digest = hashlib.sha256(executor_id.encode("utf-8")).hexdigest()
    suffix = base_path.suffix
    stem = base_path.name[: -len(suffix)] if suffix else base_path.name
    return base_path.with_name(f"{stem}.{identity_digest}{suffix}")


class ProgramRuntime:
    """Owns executor-local kernels and their controller-governed IPC."""

    def __init__(self, *, executor_id: str, ledger_path: Path | None = None) -> None:
        self.executor_id = executor_id
        self._sessions: dict[str, _KernelSession] = {}
        self._generations: dict[str, int] = {}
        self._ledger_path = ledger_path or _configured_state_ledger_path()
        self._ledger: dict[str, dict[str, Any]] = {}
        self._state_lost_reasons: dict[str, str] = {}
        self._ledger_healthy = True
        # A lost ledger must not make stale generation 1 requests valid again.
        # Keep the fallback within JavaScript's exact-integer range.
        self._initial_generation = secrets.randbelow(1 << 52) + 1
        self._idle_ttl_seconds = _positive_int_env(
            "COGNIS_PTC_IDLE_TTL_SECONDS", _DEFAULT_IDLE_TTL_SECONDS
        )
        self._max_kernels = _positive_int_env("COGNIS_PTC_MAX_KERNELS", _DEFAULT_MAX_KERNELS)
        self._load_state_ledger()
        self._lock = asyncio.Lock()
        self._closed = False

    async def execute(
        self,
        request: ProgramExecutionRequest,
        *,
        tool_call_handler: ToolCallHandler,
        output_callback: OutputCallback | None = None,
        owner: str | None = None,
    ) -> ProgramResult:
        """Execute one cell without replay; persist state only for its scope.

        ``owner`` keys the dependency environment of a skill program tool.
        """
        if self._closed:
            return self._failure(request, "runtime_closed", "Program runtime is closed.")
        if not self._ledger_healthy:
            return self._failure(
                request,
                "state_ledger_unavailable",
                "Program state recovery metadata is unavailable; execution is disabled.",
            )
        try:
            if request.input_schema is not None:
                offline_draft202012_validator(request.input_schema).check_schema(
                    request.input_schema
                )
            if request.output_schema is not None:
                offline_draft202012_validator(request.output_schema).check_schema(
                    request.output_schema
                )
            json.dumps(request.inputs, ensure_ascii=False, allow_nan=False)
        except Exception as exc:
            return self._failure(
                request,
                "invalid_program_schema",
                f"Program tool or output schema is invalid ({type(exc).__name__}).",
            )
        code_digest = hashlib.sha256(request.code.encode("utf-8")).hexdigest()
        # The tool plan stays on the controller, which resolves and verifies every
        # descriptor; the executor only echoes the plan digest.
        manifest_digest = request.tool_manifest_digest
        if request.code_digest is not None and request.code_digest != code_digest:
            return self._failure(
                request, "program_digest_mismatch", "Program digest does not match."
            )
        if request.mode == "workflow" and (
            request.program_digest is None
            or request.code_digest is None
            or request.tool_manifest_digest is None
        ):
            return self._failure(
                request,
                "workflow_digest_required",
                "Workflow programs require pinned code and tool-manifest digests.",
            )
        if request.input_schema is not None:
            failures = list(
                offline_draft202012_validator(request.input_schema).iter_errors(request.inputs)
            )
            if failures:
                return self._failure(
                    request,
                    "input_schema_invalid",
                    f"Program inputs do not match input_schema at {failures[0].json_path}.",
                )
        if (
            request.environment is not None or request.modules or request.secret_env
        ) and request.mode != "workflow":
            # Secrets and environments only ever enter a fresh, discarded kernel.
            return self._failure(
                request,
                "program_runtime_context_invalid",
                "Environments, helper modules and secrets require a workflow-mode program.",
            )
        if any(
            key.startswith("COGNIS_") or key in _RESERVED_KERNEL_ENV for key in request.secret_env
        ):
            return self._failure(
                request,
                "program_runtime_context_invalid",
                "A secret environment variable name is reserved.",
            )
        python_version = ".".join(map(str, sys.version_info[:3]))
        try:
            python_supported = not request.requires_python or python_version in SpecifierSet(
                request.requires_python
            )
        except InvalidSpecifier:
            python_supported = False
        if not python_supported:
            return self._failure(
                request,
                "program_environment_unavailable",
                f"Executor Python {python_version} does not satisfy requires-python "
                f"{request.requires_python}.",
            )
        kernel_dir: Path | None = None
        if request.environment is not None:
            if not owner:
                return self._failure(
                    request,
                    "program_runtime_context_invalid",
                    "A program environment requires the calling user's identity.",
                )
            try:
                kernel_dir = await prepare_program_environment(
                    owner=owner,
                    key=request.environment.key,
                    requirements=request.environment.requirements,
                    requires_python=request.environment.requires_python,
                    timeout_seconds=PROGRAM_ENVIRONMENT_PREPARE_SECONDS,
                )
            except (ProgramEnvironmentError, ValueError) as exc:
                return self._failure(request, "program_environment_unavailable", str(exc))
        secrets = [value for value in request.secret_env.values() if value]
        stream_output = output_callback
        redactors: dict[str, SecretStreamRedactor] = {}
        if secrets and stream_output is not None:
            # A secret can be split across stream messages; redact per stream.
            async def redacted_output(text: str, stream: str) -> None:
                redactor = redactors.setdefault(stream, SecretStreamRedactor(secrets))
                released = redactor.feed(text)
                if released:
                    await stream_output(released, stream)

            output_callback = redacted_output
        started = time.monotonic()
        limits = request.limits
        wall_seconds = _bounded_limit(
            limits.wall_seconds,
            PYTHON_EXECUTE_DEFAULT_WALL_SECONDS,
            PYTHON_EXECUTE_MAX_WALL_SECONDS,
        )
        output_budget = _bounded_limit(
            limits.output_bytes, _DEFAULT_OUTPUT_BYTES, _MAX_OUTPUT_BYTES
        )
        max_calls = _bounded_limit(limits.max_calls, _DEFAULT_CALLS, _MAX_CALLS)
        concurrency = _bounded_limit(limits.concurrency, _DEFAULT_CONCURRENCY, _DEFAULT_CONCURRENCY)
        # Mutating child calls are serialized by the controller, which owns the
        # plan and admits at most one child at a time for a writable plan.
        self._known_generation(request.scope_id)
        session: _KernelSession | None = None
        reused = False
        state: _ExecutionState | None = None
        stdout: list[str] = []
        captured_bytes = 0
        status = "failed"
        error_code: str | None = None
        error_message = ""
        error_certainty = "known"
        state_lost_reason: str | None = self._state_lost_reasons.get(request.scope_id)
        program_started = False
        try:
            session, reused, state_lost_reason = await self._get_or_start_session(
                request, kernel_dir=kernel_dir
            )
            async with session.lock:
                if not session.alive:
                    raise ProgramRuntimeError("kernel_state_lost", "Kernel state was lost.")
                state = _ExecutionState(
                    request=request,
                    handler=tool_call_handler,
                    kernel_generation=session.generation,
                    max_calls=max_calls,
                    max_concurrency=concurrency,
                    output_budget=output_budget,
                    secrets=secrets,
                )
                session.current = state
                await self._serve_ipc(session, state)
                input_json = json.dumps(
                    request.inputs, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                )
                runtime_guide = self._render_runtime_guide(
                    request=request,
                    generation=session.generation,
                    limits={
                        "wall_seconds": wall_seconds,
                        "max_calls": max_calls,
                        "concurrency": concurrency,
                        "output_bytes": output_budget,
                        "input_bytes": PROGRAM_INPUT_BUDGET_BYTES,
                    },
                )
                bind = (
                    "_ptc_current.update("
                    + repr(
                        {
                            "program_id": request.program_id,
                            "execution_id": request.execution_id,
                            "generation": session.generation,
                            "output_bytes": output_budget,
                        }
                    )
                    + "); "
                    + "inputs = _ptc_json.loads("
                    + repr(input_json)
                    + ")"
                    + "; "
                    + "_ptc_aliases = {}; "
                    + "cognis.runtime_guide = "
                    + repr(runtime_guide)
                    + "; "
                    + "_ptc_managed_tasks = set()"
                )
                if request.modules:
                    modules = {
                        module.name: [module.filename, module.source] for module in request.modules
                    }
                    bind += (
                        "; _ptc_install_modules(_ptc_json.loads("
                        + repr(json.dumps(modules, ensure_ascii=False))
                        + "))"
                    )
                binding_result = await self._execute_cell(session, bind, wall_seconds=10)
                if binding_result.get("error"):
                    raise ProgramRuntimeError(
                        "program_binding_error",
                        f"Program bindings could not be installed ({binding_result['error']}).",
                    )
                state.wall_started_at = time.monotonic()
                state.wall_paused_before = state.paused_seconds
                program_started = True
                output = await self._execute_cell(
                    session,
                    request.code,
                    wall_seconds=self._remaining(state, wall_seconds),
                    output=stdout,
                    output_callback=output_callback,
                )
                cleanup = await self._execute_cell(
                    session,
                    (
                        "_ptc_live_tasks = [task for task in _ptc_managed_tasks "
                        "if not task.done() and task is not _ptc_asyncio.current_task()]; "
                        "[task.cancel() for task in _ptc_live_tasks]; "
                        "await _ptc_asyncio.gather(*_ptc_live_tasks, return_exceptions=True); "
                        "await _ptc_request({'kind': 'cell_tasks', "
                        "'count': len(_ptc_live_tasks)})"
                    ),
                    wall_seconds=self._remaining(state, wall_seconds),
                )
                if cleanup.get("error"):
                    raise ProgramRuntimeError(
                        "cell_cleanup_failed",
                        f"Program cell cleanup failed ({cleanup['error']}).",
                    )
                captured_bytes = sum(len(item.encode("utf-8")) for item in stdout)
                if state.output_bytes > output_budget:
                    raise state.output_budget_error()
                if state.failed_error is not None:
                    raise state.failed_error
                if state.uncertain:
                    raise ProgramRuntimeError(
                        "nested_outcome_uncertain",
                        "A nested tool call has an unresolved delivery outcome.",
                        outcome_certainty="unknown",
                    )
                if output.get("error"):
                    error_message = str(output["error"])[:512]
                    raise ProgramRuntimeError("execution_error", error_message)
                # A failed child raised ToolExecutionError in the program; one the
                # code caught is handled there, and nested_failed reports it.
                if state.emit_count > 1:
                    raise ProgramRuntimeError("invalid_emit", "cognis.emit() may be called once.")
                if request.mode == "workflow" and state.emit_count != 1:
                    raise ProgramRuntimeError(
                        "missing_emit", "Workflow programs must emit exactly one JSON value."
                    )
                result_value = state.emitted if state.emit_count == 1 else None
                if state.emit_count == 1 and request.output_schema is not None:
                    failures = list(
                        offline_draft202012_validator(request.output_schema).iter_errors(
                            result_value
                        )
                    )
                    if failures:
                        raise ProgramRuntimeError(
                            "output_schema_invalid",
                            f"Program result does not match output_schema at {failures[0].json_path}.",
                        )
                status = "completed"
        except asyncio.CancelledError:
            status = "cancelled"
            error_code = "cancelled"
            error_message = "Program execution was cancelled."
            error_certainty = "unknown"
            if session is not None:
                state_lost_reason = "cancelled"
                await self._interrupt_and_discard(session, reason="cancelled")
        except TimeoutError:
            status = "timed_out"
            error_code = "program_timeout"
            if not program_started:
                error_message = "Program kernel setup timed out."
            else:
                error_message = (
                    f"Program execution exceeded its wall-time limit of {wall_seconds} seconds."
                )
            if program_started and wall_seconds < PYTHON_EXECUTE_MAX_WALL_SECONDS:
                error_message += (
                    " Rerun with a higher limits.wall_seconds (up to "
                    f"{PYTHON_EXECUTE_MAX_WALL_SECONDS})."
                )
            error_certainty = "unknown" if program_started else "known"
            if session is not None:
                state_lost_reason = "timeout"
                await self._interrupt_and_discard(session, reason="timeout")
        except ProgramRuntimeError as exc:
            error_code = exc.code
            error_message = str(exc)
            error_certainty = (
                "unknown" if state is not None and state.uncertain else exc.outcome_certainty
            )
            if program_started and exc.code in {
                "execution_error",
                "output_schema_invalid",
                "missing_emit",
                "invalid_emit",
                "program_timeout",
            }:
                error_certainty = "unknown"
            state_lost_reason = self._state_lost_reasons.get(request.scope_id, state_lost_reason)
            if exc.code == "budget_exceeded":
                status = "budget_exceeded"
            elif exc.code == "nested_outcome_uncertain":
                status = "uncertain"
            else:
                status = "failed"
            # An exception in the program's own code ends its cell normally and
            # keeps the kernel and its variables; a budget overrun may still run.
            if session is not None and exc.code == "budget_exceeded":
                state_lost_reason = exc.code
                await self._interrupt_and_discard(session, reason=exc.code)
        except Exception as exc:
            status = "failed"
            error_code = "program_runtime_error"
            error_message = f"Program runtime failed ({type(exc).__name__})."
            error_certainty = "unknown" if program_started else "known"
            logger.warning(
                "Program runtime failed",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        "program_id": request.program_id,
                        "error_type": type(exc).__name__,
                    }
                },
            )
            if session is not None:
                state_lost_reason = "runtime_failure"
                await self._interrupt_and_discard(session, reason="runtime_failure")
        finally:
            if session is not None:
                if state is not None:
                    await self._finish_ipc(session, state)
                    if session.current is state:
                        session.current = None
                    session.last_used = time.monotonic()
                session.busy = False
                if request.mode == "workflow" and session.alive:
                    state_lost_reason = "workflow_terminal"
                    await self._discard_session(session, reason="workflow_terminal")

        if status != "completed" and state is not None and state.uncertain:
            # A child still in flight at the failure settles only during teardown.
            error_certainty = "unknown"
        if stream_output is not None:
            for stream, redactor in redactors.items():
                # A failed run may have stopped streaming in the middle of a secret.
                tail = redactor.flush(truncated=status != "completed")
                if tail:
                    with contextlib.suppress(Exception):
                        await stream_output(tail, stream)
        generation = (
            session.generation
            if session is not None and session.alive
            else self._known_generation(request.scope_id)
        )
        result_value = state.emitted if state is not None and state.emit_count == 1 else None
        combined = "".join(stdout)
        if secrets:
            # Nothing a program tool prints, emits or raises leaves with its secrets.
            combined = redact_secret_text(combined, secrets, truncated=status != "completed")
            result_value = redact_secret_values(result_value, secrets)
            error_message = redact_secret_values(error_message, secrets)
        preview = combined.encode("utf-8")[:_INLINE_PREVIEW_BYTES].decode("utf-8", errors="ignore")
        return ProgramResult(
            program_id=request.program_id,
            program_digest=request.program_digest,
            code_digest=code_digest,
            tool_manifest_digest=manifest_digest,
            kernel_generation=generation,
            kernel_reused=reused,
            state_lost_reason=state_lost_reason,
            status=status,
            result=result_value if status == "completed" else None,
            error=(
                {
                    "code": error_code or "program_failed",
                    "bounded_message": error_message[:1024],
                    "retryable": False,
                    "outcome_certainty": error_certainty,
                }
                if status != "completed"
                else None
            ),
            stdout_preview=preview,
            nested_admitted=state.admitted if state is not None else 0,
            nested_completed=state.completed if state is not None else 0,
            nested_failed=state.failed if state is not None else 0,
            wall_ms=max(0, int((time.monotonic() - started) * 1000)),
            output_bytes=state.output_bytes if state is not None else captured_bytes,
            cost_complete=False,
            child_call_references=state.child_call_references if state is not None else [],
            child_call_overflow=state.child_call_overflow if state is not None else False,
        )

    async def status(self, scope_id: str) -> dict[str, Any]:
        """Return kernel metadata without exposing namespace values."""
        if not self._ledger_healthy:
            raise ProgramRuntimeError(
                "state_ledger_unavailable",
                "Program state recovery metadata is unavailable.",
            )
        session = self._sessions.get(scope_id)
        if session is None:
            return {
                "state": "absent",
                "kernel_generation": self._known_generation(scope_id),
                "state_lost_reason": self._state_lost_reasons.get(scope_id),
            }
        return {
            "state": "running" if session.busy or session.current is not None else "idle",
            "kernel_generation": session.generation,
            "kernel_id": session.kernel_id,
            "last_used_monotonic": session.last_used,
            "active_program_id": (
                session.current.request.program_id if session.current is not None else None
            ),
        }

    async def terminate_scope(
        self, scope_id: str, *, reason: str = "scope_terminal"
    ) -> dict[str, Any]:
        """Discard one conversation or workflow scope when its owner is terminal."""
        if not isinstance(scope_id, str) or not scope_id:
            raise ValueError("A program scope ID is required.")
        if reason not in _TERMINAL_SCOPE_REASONS:
            reason = "scope_terminal"
        async with self._lock:
            session = self._sessions.get(scope_id)
            if session is None:
                existing = self._ledger.get(self._scope_key(scope_id))
                if (
                    existing is None
                    or existing.get("state_lost_reason") not in _TERMINAL_SCOPE_REASONS
                ):
                    generation = max(self._known_generation(scope_id), 1) + 1
                    self._persist_scope(scope_id, generation, active=False, reason=reason)
                else:
                    generation = self._known_generation(scope_id)
                return {
                    "closed": 0,
                    "kernel_generation": generation,
                    "state_lost_reason": self._state_lost_reasons.get(scope_id),
                }
            if session.current is not None or session.busy:
                await self._interrupt_and_discard(session, reason=reason)
            else:
                await self._discard_session(session, reason=reason)
        return {
            "closed": 1,
            "kernel_generation": self._known_generation(scope_id),
            "state_lost_reason": self._state_lost_reasons.get(scope_id),
        }

    def update_status(self, params: dict[str, Any]) -> bool:
        """Pause/resume the active-cell wall clock for ordinary approval waits."""
        scope_id = params.get("scope_id")
        session = self._sessions.get(scope_id) if isinstance(scope_id, str) else None
        state = session.current if session is not None else None
        if state is None:
            return False
        request = state.request
        if (
            params.get("program_id") != request.program_id
            or params.get("execution_id") != request.execution_id
            or params.get("kernel_generation") != state.kernel_generation
        ):
            return False
        sequence = params.get("sequence")
        status = params.get("status")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            return False
        if status == "awaiting_approval":
            state.awaiting_approvals.add(sequence)
            if state.pause_started is None:
                state.pause_started = time.monotonic()
        elif status == "running":
            state.awaiting_approvals.discard(sequence)
            if not state.awaiting_approvals and state.pause_started is not None:
                state.paused_seconds += time.monotonic() - state.pause_started
                state.pause_started = None
        else:
            return False
        state.status_changed.set()
        return True

    async def reset(self, scope_id: str, expected_generation: int) -> dict[str, Any]:
        """Explicitly discard one matching idle kernel and advance its generation."""
        if not self._ledger_healthy:
            raise ProgramRuntimeError(
                "state_ledger_unavailable",
                "Program state recovery metadata is unavailable.",
            )
        async with self._lock:
            # Loads a persisted terminal reason after an executor restart.
            self._known_generation(scope_id)
            if self._state_lost_reasons.get(scope_id) in _TERMINAL_SCOPE_REASONS:
                raise ProgramRuntimeError(
                    "scope_terminal", "A terminal program scope cannot be reset."
                )
            session = self._sessions.get(scope_id)
            if session is not None:
                if session.generation != expected_generation:
                    raise ProgramRuntimeError("stale_generation", "Kernel generation is stale.")
                if session.busy or session.current is not None:
                    raise ProgramRuntimeError("kernel_busy", "An active program cannot be reset.")
                await self._discard_session(session, reason="explicit_reset")
            elif expected_generation != self._known_generation(scope_id):
                raise ProgramRuntimeError("stale_generation", "Kernel generation is stale.")
            generation = (
                self._generations[scope_id]
                if session is not None
                else max(expected_generation, self._known_generation(scope_id)) + 1
            )
            self._persist_scope(scope_id, generation, active=False, reason="explicit_reset")
        return {
            "state": "reset",
            "kernel_generation": generation,
            "state_lost_reason": "explicit_reset",
        }

    async def close(self) -> None:
        """Stop all managed kernels during executor shutdown."""
        self._closed = True
        sessions = list(self._sessions.values())
        await asyncio.gather(
            *(self._discard_session(session, reason="executor_shutdown") for session in sessions),
            return_exceptions=True,
        )

    async def _get_or_start_session(
        self, request: ProgramExecutionRequest, *, kernel_dir: Path | None = None
    ) -> tuple[_KernelSession, bool, str | None]:
        """Reuse the live scope kernel or start one, returning why earlier state is gone."""
        async with self._lock:
            # Reaping and eviction run under the lock so terminate_scope and reset
            # never observe a half-discarded kernel or have their record overwritten.
            await self._reap_idle()
            current = self._sessions.get(request.scope_id)
            if (
                current is not None
                and not current.busy
                and current.current is None
                and not await current.manager.is_alive()
            ):
                # A kernel process that exited holds no variables to protect.
                await _settle_under_lock(self._discard_session(current, reason="kernel_exited"))
                current = None
            if current is not None:
                # Only a live kernel holds variables. A caller that names another
                # generation would see or overwrite state it does not know about.
                if (
                    request.expected_generation is not None
                    and current.generation != request.expected_generation
                ):
                    raise ProgramRuntimeError("stale_generation", "Kernel generation is stale.")
                if not current.alive:
                    raise ProgramRuntimeError("kernel_state_lost", "Kernel state was lost.")
                if current.busy or current.current is not None:
                    raise ProgramRuntimeError("kernel_busy", "A program is already active.")
                current.busy = True
                return current, True, None
            scope_record = self._ledger.get(self._scope_key(request.scope_id))
            generation = self._known_generation(request.scope_id)
            if (
                scope_record is not None
                and scope_record.get("state_lost_reason") in _TERMINAL_SCOPE_REASONS
            ):
                raise ProgramRuntimeError(
                    "scope_terminal",
                    "A terminal program scope cannot be executed.",
                )
            # Without a live kernel there is no state to protect: run in a fresh
            # kernel and report why any earlier state is gone.
            state_lost_reason = self._state_lost_reasons.get(request.scope_id)
            if request.expected_generation is not None:
                state_lost_reason = state_lost_reason or "kernel_state_lost"
                # A lost ledger can derive the caller's generation again; the fresh
                # kernel must not look like the one whose state the caller expects.
                generation = max(generation, request.expected_generation + 1)
            if len(self._sessions) >= self._max_kernels:
                idle = [
                    session
                    for session in self._sessions.values()
                    if not session.busy and session.current is None
                ]
                if not idle:
                    raise ProgramRuntimeError(
                        "kernel_capacity",
                        "Executor program kernel capacity is exhausted.",
                        retryable=True,
                    )
                least_recent = min(idle, key=lambda session: session.last_used)
                await _settle_under_lock(
                    self._discard_session(least_recent, reason="capacity_evicted")
                )
            self._persist_scope(request.scope_id, generation, active=True, reason=None)
            try:
                session = await self._start_session(
                    request.scope_id,
                    generation,
                    kernel_dir=kernel_dir,
                    secret_env=request.secret_env,
                )
            except Exception:
                self._persist_scope(
                    request.scope_id, generation + 1, active=False, reason="kernel_start_failed"
                )
                if kernel_dir is not None:
                    invalidate_program_environment(kernel_dir)
                raise
            session.busy = True
            self._sessions[request.scope_id] = session
            self._generations[request.scope_id] = generation
            return session, False, state_lost_reason

    async def _start_session(
        self,
        scope_id: str,
        generation: int,
        *,
        kernel_dir: Path | None = None,
        secret_env: dict[str, str] | None = None,
    ) -> _KernelSession:
        if kernel_dir is None:
            manager = AsyncKernelManager(kernel_name="python3")
            environment = dict(os.environ)
        else:
            # The kernel runs on the dependency environment's interpreter.
            manager = AsyncKernelManager(
                kernel_name=PROGRAM_KERNEL_NAME,
                kernel_spec_manager=KernelSpecManager(kernel_dirs=[str(kernel_dir)]),
            )
            environment = {
                key: value
                for key, value in os.environ.items()
                if key not in _ENVIRONMENT_KERNEL_UNSET
            }
            # Subprocesses of the program find the environment's tools first.
            bin_dir = str(kernel_dir.parent / "python-env" / "bin")
            environment["PATH"] = os.pathsep.join(
                item for item in (bin_dir, environment.get("PATH", "")) if item
            )
        temporary_directory = tempfile.mkdtemp(prefix="cognis-ptc-")
        socket_path = os.path.join(temporary_directory, "rpc.sock")
        token = secrets.token_urlsafe(32)
        try:
            await manager.start_kernel(
                cwd=temporary_directory,
                env={
                    **environment,
                    # Only this fresh kernel's process sees a program tool's secrets.
                    **(secret_env or {}),
                    "COGNIS_PTC_SOCKET": socket_path,
                    "COGNIS_PTC_TOKEN": token,
                },
            )
            client = manager.client()
            client.start_channels()
            await client.wait_for_ready(timeout=30)
            session = _KernelSession(
                scope_id=scope_id,
                generation=generation,
                manager=manager,
                client=client,
                kernel_id=str(manager.kernel_id),
                socket_path=socket_path,
                temporary_directory=temporary_directory,
            )
            bootstrap_result = await self._execute_cell(
                session, _bootstrap_code(socket_path, token), wall_seconds=30
            )
            if bootstrap_result.get("error"):
                raise ProgramRuntimeError(
                    "kernel_bootstrap_error",
                    f"Kernel program API setup failed ({bootstrap_result['error']}).",
                )
            return session
        except BaseException:
            with contextlib.suppress(Exception):
                await manager.shutdown_kernel(now=True)
            shutil.rmtree(temporary_directory, ignore_errors=True)
            raise

    async def _execute_cell(
        self,
        session: _KernelSession,
        code: str,
        *,
        wall_seconds: float,
        output: list[str] | None = None,
        output_callback: OutputCallback | None = None,
    ) -> dict[str, Any]:
        client = session.client
        message_id = client.execute(code, allow_stdin=False, stop_on_error=True)
        output = output if output is not None else []
        error: str | None = None
        state = session.current
        paused_before = state.paused_seconds if state is not None else 0.0
        cell_started = time.monotonic()
        message_task = asyncio.create_task(client.get_iopub_msg())
        status_task: asyncio.Task[bool] | None = None
        try:
            while True:
                if state is not None and state.status_changed.is_set():
                    state.status_changed.clear()
                if state is not None and state.awaiting_approvals:
                    remaining: float | None = None
                else:
                    now = time.monotonic()
                    paused = state.paused_seconds - paused_before if state is not None else 0.0
                    if state is not None and state.pause_started is not None:
                        paused += now - state.pause_started
                    remaining = wall_seconds - (now - cell_started - paused)
                    if remaining <= 0:
                        raise TimeoutError
                if state is not None:
                    status_task = asyncio.create_task(state.status_changed.wait())
                    done, _pending = await asyncio.wait(
                        {message_task, status_task},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        raise TimeoutError
                    if status_task in done and message_task not in done:
                        state.status_changed.clear()
                        status_task = None
                        continue
                    status_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await status_task
                    status_task = None
                else:
                    try:
                        await asyncio.wait_for(message_task, timeout=remaining)
                    except TimeoutError:
                        raise
                message = message_task.result()
                message_task = asyncio.create_task(client.get_iopub_msg())
                if message.get("parent_header", {}).get("msg_id") != message_id:
                    continue
                kind = message.get("header", {}).get("msg_type")
                content = message.get("content", {})
                if kind == "stream":
                    text = content.get("text")
                    if isinstance(text, str):
                        output.append(text)
                        if state is not None:
                            state.output_bytes += len(text.encode("utf-8"))
                            if state.output_bytes > _MAX_OUTPUT_BYTES:
                                raise state.output_budget_error()
                        if output_callback is not None:
                            with contextlib.suppress(Exception):
                                stream = "stderr" if content.get("name") == "stderr" else "stdout"
                                await output_callback(text, stream)
                elif kind == "error":
                    error = (
                        f"{content.get('ename') or 'PythonError'}: "
                        f"{content.get('evalue') or 'program failed'}"
                    )
                    if state is not None and state.secrets:
                        # Redact before truncating, or a cut secret no longer matches.
                        error = redact_secret_values(error, state.secrets)
                    error = error[:512]
                elif kind == "execute_result":
                    data = content.get("data")
                    text = data.get("text/plain") if isinstance(data, dict) else None
                    if isinstance(text, str):
                        output.append(text)
                        if state is not None:
                            state.output_bytes += len(text.encode("utf-8"))
                            if state.output_bytes > _MAX_OUTPUT_BYTES:
                                raise state.output_budget_error()
                        if output_callback is not None:
                            with contextlib.suppress(Exception):
                                await output_callback(text, "stdout")
                elif kind == "status" and content.get("execution_state") == "idle":
                    break
        finally:
            for task in (message_task, status_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (message_task, status_task) if task is not None),
                return_exceptions=True,
            )
        return {"error": error}

    async def _serve_ipc(self, session: _KernelSession, state: _ExecutionState) -> None:
        if session.socket_path is None:
            raise ProgramRuntimeError("ipc_unavailable", "Program IPC is unavailable.")

        async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            if task is not None:
                session.ipc_tasks.add(task)
            try:
                raw = await reader.readline()
                if not raw or len(raw) > _MAX_KERNEL_REQUEST_BYTES:
                    raise ProgramRuntimeError("invalid_ipc", "Program request is too large.")
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ProgramRuntimeError("invalid_ipc", "Invalid program request.")
                if message.get("token") != session.ipc_token:
                    # The random socket path is the primary private capability;
                    # the token also rejects stale or accidental local clients.
                    raise ProgramRuntimeError(
                        "invalid_ipc", "Program request authentication failed."
                    )
                line = await self._dispatch_ipc(state, message)
                writer.writelines((line, b"\n"))
                await writer.drain()
            except ProgramRuntimeError as exc:
                response = {
                    "is_error": True,
                    "text": str(exc),
                    "code": exc.code,
                    "outcome_certainty": exc.outcome_certainty,
                }
                with contextlib.suppress(Exception):
                    writer.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")
                    await writer.drain()
            except (ValueError, TypeError, json.JSONDecodeError):
                response = {"is_error": True, "text": "Invalid program IPC payload."}
                with contextlib.suppress(Exception):
                    writer.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")
                    await writer.drain()
            except Exception as exc:
                logger.warning(
                    # The executor's text journal does not render extra_data.
                    "Program IPC request failed: error_type=%s",
                    type(exc).__name__,
                    extra={"extra_data": {"error_type": type(exc).__name__}},
                )
                reason = str(exc).strip()[:500] or "no detail"
                with contextlib.suppress(Exception):
                    writer.write(
                        json.dumps(
                            {
                                "is_error": True,
                                "text": f"Program tool call failed ({type(exc).__name__}): {reason}",
                                "outcome_certainty": ("unknown" if state.uncertain else "known"),
                            },
                            separators=(",", ":"),
                        ).encode()
                        + b"\n"
                    )
                    await writer.drain()
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                if task is not None:
                    session.ipc_tasks.discard(task)

        # Kernel started with the token in its environment. The path is private
        # to the executor-owned temporary directory (0700 from mkdtemp).
        # Each supervisor invocation rotates the kernel-side token so retained
        # helpers cannot dispatch a completed execution.
        token = secrets.token_urlsafe(32)
        session.ipc_token = token
        await self._execute_cell(
            session,
            f"_ptc_token = {token!r}",
            wall_seconds=10,
        )
        session.socket_server = await asyncio.start_unix_server(
            accept, path=session.socket_path, limit=_MAX_KERNEL_REQUEST_BYTES
        )
        os.chmod(session.socket_path, 0o600)

    async def _dispatch_ipc(self, state: _ExecutionState, message: dict[str, Any]) -> bytes:
        """Handle one kernel request and return its encoded response line."""
        request = state.request
        if (
            message.get("program_id") != request.program_id
            or message.get("execution_id") != request.execution_id
            or message.get("kernel_generation") != state.kernel_generation
        ):
            raise ProgramRuntimeError("stale_execution", "Program execution binding is stale.")
        kind = message.get("kind")
        if kind == "emit":
            state.emit_count += 1
            if state.emit_count != 1:
                raise ProgramRuntimeError("invalid_emit", "cognis.emit() may be called once.")
            if "value" in message:
                try:
                    emitted_bytes = _json_size(message["value"])
                    json.dumps(message["value"], allow_nan=False)
                except (TypeError, ValueError) as exc:
                    raise ProgramRuntimeError(
                        "invalid_emit", "cognis.emit() requires a JSON value."
                    ) from exc
            else:
                # The kernel reports a value larger than the output budget by
                # size only; anything else without a value is malformed.
                reported = message.get("value_bytes")
                if (
                    isinstance(reported, bool)
                    or not isinstance(reported, int)
                    or reported <= state.output_budget
                ):
                    raise ProgramRuntimeError("invalid_ipc", "Invalid program emit request.")
                emitted_bytes = reported
            state.output_bytes += emitted_bytes
            if state.output_bytes > state.output_budget:
                raise state.fail(state.output_budget_error())
            state.emitted = message["value"]
            return _ipc_line({"kind": "emit_ack"})
        if kind == "cell_tasks":
            count = message.get("count")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ProgramRuntimeError("invalid_task_count", "Invalid program task count.")
            if count:
                state.fail(
                    ProgramRuntimeError(
                        "detached_tasks", "Background tasks were stopped at the cell boundary."
                    )
                )
            return _ipc_line({"kind": "cell_tasks_ack"})
        if kind == "tool_lookup":
            if contains_secret_value(message.get("query"), state.secrets):
                raise ProgramRuntimeError(
                    "secret_in_arguments",
                    "A tool lookup contains a credential value; it was refused.",
                )
            try:
                lookup = ProgramToolLookup(
                    program_id=request.program_id,
                    execution_id=request.execution_id,
                    kernel_generation=state.kernel_generation,
                    sequence=message.get("sequence"),
                    operation=message.get("operation"),
                    query=message.get("query"),
                    limit=message.get("limit", 10),
                )
            except ValueError as exc:
                raise ProgramRuntimeError("invalid_ipc", "Invalid tool lookup request.") from exc
            value = await state.handler(lookup)
            found = value.data if isinstance(value.data, list) else [value.data]
            for item in found:
                if isinstance(item, dict) and item.get("read_only") is True:
                    state.read_only_tools.add(
                        (str(item.get("tool_id")), str(item.get("schema_hash")))
                    )
            return _ipc_line(value.model_dump(mode="json"))
        if kind != "tool_call":
            raise ProgramRuntimeError("invalid_ipc", "Unsupported program IPC operation.")
        if state.uncertain:
            raise ProgramRuntimeError(
                "nested_outcome_uncertain",
                "A nested tool call has an unresolved delivery outcome.",
                outcome_certainty="unknown",
            )
        sequence = message.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ProgramRuntimeError("invalid_sequence", "Invalid program call sequence.")
        tool_id = message.get("tool_id")
        schema_hash = message.get("schema_hash")
        if not isinstance(tool_id, str) or not tool_id or not isinstance(schema_hash, str):
            raise ProgramRuntimeError("tool_not_in_plan", "Tool is not in this execution plan.")
        arguments = message.get("arguments")
        if not isinstance(arguments, dict):
            raise ProgramRuntimeError("invalid_arguments", "Tool arguments must be an object.")
        if contains_secret_value(arguments, state.secrets):
            # Nested arguments reach Intaris and the session log; a secret never does.
            state.failed += 1
            raise ProgramRuntimeError(
                "secret_in_arguments",
                "A nested tool call's arguments contain a credential value; it was refused.",
            )
        fingerprint = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
        async with state.lock:
            previous = state.sequence_ids.get(sequence)
            if previous is not None:
                if previous != fingerprint:
                    raise ProgramRuntimeError(
                        "sequence_conflict", "Program sequence was reused with different arguments."
                    )
                raise ProgramRuntimeError(
                    "duplicate_delivery", "Duplicate program tool delivery was not re-executed."
                )
            if state.admitted >= state.max_calls:
                state.failed += 1
                raise ProgramRuntimeError("budget_exceeded", "Program tool-call budget exhausted.")
            state.sequence_ids[sequence] = fingerprint
            state.admitted += 1
        waiting_for_slot = False
        active_slot = False
        async with state.admission_lock:
            if state.active_calls < state.max_concurrency:
                state.active_calls += 1
                active_slot = True
            elif state.pending_calls < _MAX_PENDING_CHILD_CALLS:
                state.pending_calls += 1
                waiting_for_slot = True
            else:
                state.failed += 1
                raise ProgramRuntimeError(
                    "pending_call_capacity",
                    "Program child-call queue is full.",
                    retryable=True,
                )
        try:
            async with state.semaphore:
                if waiting_for_slot:
                    async with state.admission_lock:
                        state.pending_calls -= 1
                        state.active_calls += 1
                        waiting_for_slot = False
                        active_slot = True
                if state.uncertain:
                    raise ProgramRuntimeError(
                        "nested_outcome_uncertain",
                        "A nested tool call has an unresolved delivery outcome.",
                        outcome_certainty="unknown",
                    )
                call = ProgramToolCall(
                    program_id=request.program_id,
                    execution_id=request.execution_id,
                    kernel_generation=state.kernel_generation,
                    sequence=sequence,
                    tool_id=tool_id,
                    schema_hash=schema_hash,
                    arguments=arguments,
                )
                task = asyncio.current_task()
                if task is not None:
                    state.active_tasks.add(task)
                try:
                    value = await state.handler(call)
                    if value.outcome_certainty == "unknown":
                        state.uncertain = True
                    state.reference(value.call_id)
                    if value.is_error:
                        state.failed += 1
                    else:
                        state.completed += 1
                    # The budget counts exactly the bytes the kernel receives.
                    line = encode_program_value(value.model_dump(mode="json"))
                    del value
                    state.input_bytes += len(line)
                    if state.input_bytes > PROGRAM_INPUT_BUDGET_BYTES:
                        # The kept error's traceback must not pin the rejected result.
                        del line
                        raise state.fail(state.input_budget_error())
                    return line
                except asyncio.CancelledError:
                    state.failed += 1
                    state.uncertain = True
                    state.failed_error = ProgramRuntimeError(
                        "nested_outcome_uncertain",
                        "A dispatched child call was cancelled before its outcome was reconciled.",
                        outcome_certainty="unknown",
                    )
                    raise
                except Exception as exc:
                    state.failed += 1
                    # A read that failed in transit (an RPC deadline) changed
                    # nothing; the program may catch it and continue.
                    if (tool_id, schema_hash) not in state.read_only_tools and getattr(
                        exc, "outcome_certainty", "unknown"
                    ) == "unknown":
                        state.uncertain = True
                        state.failed_error = ProgramRuntimeError(
                            "nested_outcome_uncertain",
                            "A nested tool call has an unresolved delivery outcome.",
                            outcome_certainty="unknown",
                        )
                    raise
                finally:
                    if task is not None:
                        state.active_tasks.discard(task)
        finally:
            async with state.admission_lock:
                if active_slot:
                    state.active_calls -= 1
                elif waiting_for_slot:
                    state.pending_calls -= 1

    async def _finish_ipc(self, session: _KernelSession, state: _ExecutionState) -> None:
        if session.socket_server is not None:
            session.socket_server.close()
            with contextlib.suppress(Exception):
                await session.socket_server.wait_closed()
            session.socket_server = None
        if session.socket_path is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(session.socket_path)
        if state.active_tasks:
            for task in tuple(state.active_tasks):
                task.cancel()
            await asyncio.gather(*state.active_tasks, return_exceptions=True)
            state.active_tasks.clear()

    async def _interrupt_and_discard(
        self, session: _KernelSession, *, reason: str = "execution_interrupted"
    ) -> None:
        if not session.alive:
            return
        with contextlib.suppress(Exception):
            await session.manager.interrupt_kernel()
            await asyncio.sleep(_INTERRUPT_GRACE_SECONDS)
        await self._discard_session(session, reason=reason)

    async def _discard_session(self, session: _KernelSession, *, reason: str) -> None:
        if not session.alive:
            return
        session.alive = False
        if session.socket_server is not None:
            session.socket_server.close()
            with contextlib.suppress(Exception):
                await session.socket_server.wait_closed()
            session.socket_server = None
        for task in tuple(session.ipc_tasks):
            if task is not asyncio.current_task():
                task.cancel()
        if session.ipc_tasks:
            await asyncio.gather(
                *(task for task in session.ipc_tasks if task is not asyncio.current_task()),
                return_exceptions=True,
            )
        with contextlib.suppress(Exception):
            session.client.stop_channels()
        with contextlib.suppress(Exception):
            await session.manager.shutdown_kernel(now=True)
        if session.temporary_directory:
            shutil.rmtree(session.temporary_directory, ignore_errors=True)
        self._sessions.pop(session.scope_id, None)
        next_generation = (
            max(
                self._generations.get(session.scope_id, session.generation),
                session.generation,
            )
            + 1
        )
        with contextlib.suppress(ProgramRuntimeError):
            self._persist_scope(
                session.scope_id,
                next_generation,
                active=False,
                reason=reason,
            )
        logger.info(
            "Program kernel discarded",
            extra={
                "extra_data": {
                    "executor_id": self.executor_id,
                    "kernel_id": session.kernel_id,
                    "kernel_generation": session.generation,
                    "reason": reason,
                }
            },
        )

    async def _reap_idle(self) -> None:
        now = time.monotonic()
        expired = [
            session
            for session in self._sessions.values()
            if not session.busy
            and session.current is None
            and now - session.last_used >= self._idle_ttl_seconds
        ]
        if expired:
            await _settle_under_lock(
                asyncio.gather(
                    *(self._discard_session(session, reason="idle_expired") for session in expired),
                    return_exceptions=True,
                )
            )

    def _scope_key(self, scope_id: str) -> str:
        value = f"{self.executor_id}\0{scope_id}".encode()
        return hashlib.sha256(value).hexdigest()

    def _known_generation(self, scope_id: str) -> int:
        generation = self._generations.get(scope_id)
        if generation is not None:
            return generation
        record = self._ledger.get(self._scope_key(scope_id))
        if record is None:
            generation = self._initial_generation
        else:
            generation = int(record["generation"])
            reason = record.get("state_lost_reason")
            if isinstance(reason, str) and reason:
                self._state_lost_reasons[scope_id] = reason
        self._generations[scope_id] = generation
        return generation

    def _load_state_ledger(self) -> None:
        """Recover generations without storing code, arguments, or kernel state."""
        try:
            self._ledger_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self._ledger_path.exists():
                return
            payload = json.loads(self._ledger_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("version") != 1:
                raise ValueError("unsupported PTC state ledger")
            raw_records = payload.get("scopes")
            if not isinstance(raw_records, dict):
                raise ValueError("malformed PTC state ledger")
            for key, value in raw_records.items():
                if (
                    not isinstance(key, str)
                    or len(key) != 64
                    or not isinstance(value, dict)
                    or isinstance(value.get("generation"), bool)
                    or not isinstance(value.get("generation"), int)
                    or value["generation"] < 1
                    or not isinstance(value.get("active"), bool)
                ):
                    raise ValueError("malformed PTC scope ledger record")
                record = dict(value)
                if record["active"]:
                    record["generation"] += 1
                    record["active"] = False
                    record["state_lost_reason"] = "executor_restart"
                self._ledger[key] = record
            self._persist_ledger()
        except Exception as exc:
            self._ledger_healthy = False
            logger.error(
                "Program state ledger could not be loaded",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        "error_type": type(exc).__name__,
                    }
                },
            )

    def _persist_scope(
        self,
        scope_id: str,
        generation: int,
        *,
        active: bool,
        reason: str | None,
    ) -> None:
        if not self._ledger_healthy:
            raise ProgramRuntimeError(
                "state_ledger_unavailable",
                "Program state recovery metadata is unavailable.",
            )
        record = {
            "generation": generation,
            "active": active,
            "state_lost_reason": reason,
        }
        self._ledger[self._scope_key(scope_id)] = record
        self._generations[scope_id] = generation
        if reason:
            self._state_lost_reasons[scope_id] = reason
        elif active:
            self._state_lost_reasons.pop(scope_id, None)
        try:
            self._persist_ledger()
        except Exception as exc:
            self._ledger_healthy = False
            logger.error(
                "Program state ledger could not be persisted",
                extra={
                    "extra_data": {
                        "executor_id": self.executor_id,
                        "error_type": type(exc).__name__,
                    }
                },
            )
            raise ProgramRuntimeError(
                "state_ledger_unavailable",
                "Program state recovery metadata could not be persisted.",
            ) from exc

    def _persist_ledger(self) -> None:
        payload = json.dumps(
            {"version": 1, "scopes": self._ledger},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        self._ledger_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary_path = tempfile.mkstemp(
            prefix="program-state-", dir=self._ledger_path.parent
        )
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, self._ledger_path)
            os.chmod(self._ledger_path, 0o600)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_path)

    def _failure(self, request: ProgramExecutionRequest, code: str, message: str) -> ProgramResult:
        return ProgramResult(
            program_id=request.program_id,
            program_digest=request.program_digest,
            code_digest=request.code_digest,
            tool_manifest_digest=request.tool_manifest_digest,
            kernel_generation=self._known_generation(request.scope_id),
            status="failed",
            error={
                "code": code,
                "bounded_message": message[:1024],
                "retryable": False,
                "outcome_certainty": "known",
            },
        )

    @staticmethod
    def _render_runtime_guide(
        *,
        request: ProgramExecutionRequest,
        generation: int,
        limits: dict[str, Any],
    ) -> str:
        from cognis.program_guidance import render_runtime_guide

        return render_runtime_guide(
            generation=str(generation),
            executor_policy=request.executor_policy,
            imports=[],
            limits=limits,
            discovery={
                "enabled": True,
                "methods": [
                    "cognis.tools.search",
                    "cognis.tools.describe",
                    "cognis.tools.load",
                ],
                "scope": "effective eligible tool plan",
                "aliases": "cognis.tools.<alias> resolves through describe on first call",
            },
            exception_types=["ToolExecutionError"],
        )

    @staticmethod
    def _remaining(state: _ExecutionState, wall_seconds: float) -> float:
        if state.wall_started_at is None:
            return wall_seconds
        now = time.monotonic()
        paused = state.paused_seconds - state.wall_paused_before
        if state.pause_started is not None:
            paused += now - state.pause_started
        remaining = wall_seconds - (now - state.wall_started_at - paused)
        if remaining <= 0:
            raise TimeoutError
        return remaining


__all__ = ["ProgramRuntime", "ProgramRuntimeError", "ToolCallHandler", "OutputCallback"]
