"""Controller-owned, bounded and killable analytics process pool."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MAX_JOB_BYTES = 32_000_000
# One evaluated page may return this much; a whole-document job returns at most
# this per page of the document (eight pages at most).
MAX_RESULT_BYTES = 2_000_000
MAX_DOCUMENT_RESULT_BYTES = 8 * MAX_RESULT_BYTES
# Error categories a worker passes through by name; every other failure is
# "evaluation_failed" so engine messages never leave the worker.
INVALID_PARAMETERS = "invalid_parameters"
# A source the worker cannot rewrite without changing values a statement did not touch.
SOURCE_REWRITE_UNSUPPORTED = "source_rewrite_unsupported"
# A live export runs bindings once on the server, so they must not read parameters.
LIVE_EXPORT_BOUND_PARAMETERS = "live_export_bound_parameters"
PASSED_ERRORS = frozenset(
    {INVALID_PARAMETERS, SOURCE_REWRITE_UNSUPPORTED, LIVE_EXPORT_BOUND_PARAMETERS}
)


class EvaluationError(ValueError):
    """Safe analytics error category; never includes source bytes.

    ``message`` carries only a statement's own bounded error() text. ``details`` is
    a data_sql failure for its caller: DuckDB's class, the failing statement and, for
    parser, catalog and binder errors of a statement without parameters, its text.
    """

    def __init__(
        self, code: str, message: str | None = None, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(code)
        self.message = message
        self.details = details


@dataclass
class _Worker:
    process: asyncio.subprocess.Process | None = None


class EvaluationRuntime:
    """One controller lifecycle owns workers, admission, cancellation and replacement."""

    def __init__(self, *, workers: int = 2, queue_size: int = 8, timeout: float = 5.0) -> None:
        self._available: asyncio.Queue[_Worker] = asyncio.Queue(maxsize=workers)
        self._workers = [_Worker() for _ in range(workers)]
        for worker in self._workers:
            self._available.put_nowait(worker)
        self._admitted = 0
        self._capacity = workers + queue_size
        self._timeout = timeout
        self._closed = False
        self._extension_directory = os.environ.get(
            "COGNIS_DUCKDB_EXTENSION_DIRECTORY", str(Path.home() / ".duckdb" / "extensions")
        )

    async def _stop(self, worker: _Worker) -> None:
        process, worker.process = worker.process, None
        if process is not None:
            if process.returncode is None:
                process.kill()
            await process.wait()

    async def evaluate(self, job: dict[str, Any], *, timeout: float | None = None) -> Any:
        """Run one job without blocking the event loop; overload is a visible error."""
        async with self.admit() as execute:
            return await execute(job, timeout=timeout)

    @asynccontextmanager
    async def admit(self) -> AsyncIterator[Callable[..., Awaitable[Any]]]:
        """Bound the whole request, including source staging before worker dispatch.

        The yielded callable takes a job and an optional per-job ``timeout`` that
        replaces the runtime default for that job.
        """
        if self._closed or self._admitted >= self._capacity:
            raise EvaluationError("evaluation_busy")
        self._admitted += 1
        try:
            yield self._execute
        finally:
            self._admitted -= 1

    async def _execute(self, job: dict[str, Any], *, timeout: float | None = None) -> Any:
        encoded = json.dumps(job, allow_nan=False, separators=(",", ":")).encode() + b"\n"
        if len(encoded) > MAX_JOB_BYTES:
            raise EvaluationError("evaluation_input_limit")
        worker = None
        try:
            async with asyncio.timeout(self._timeout if timeout is None else timeout):
                worker = await self._available.get()
                if self._closed:
                    raise EvaluationError("evaluation_unavailable")
                if worker.process is None:
                    worker.process = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-m",
                        "cognis.core.evaluation_worker",
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        limit=MAX_DOCUMENT_RESULT_BYTES + 4096,
                        env={
                            "PATH": os.defpath,
                            "LANG": "C.UTF-8",
                            "OPENBLAS_NUM_THREADS": "1",
                            "OMP_NUM_THREADS": "1",
                            # SQLite's native loader otherwise exhausts the address-space cap with glibc arenas.
                            "MALLOC_ARENA_MAX": "2",
                            "COGNIS_DUCKDB_EXTENSION_DIRECTORY": self._extension_directory,
                        },
                    )
                process = worker.process
                assert process.stdin is not None and process.stdout is not None
                process.stdin.write(encoded)
                await process.stdin.drain()
                output = await process.stdout.readline()
                if not output:
                    code = await process.wait()
                    logger.warning(
                        "Rich evaluation worker exited: pid=%s exit_code=%s", process.pid, code
                    )
                    raise EvaluationError("evaluation_worker_lost")
                result = json.loads(output)
                if "error" in result:
                    raise EvaluationError(
                        result["error"], result.get("message"), result.get("details")
                    )
                return result["value"]
        except TimeoutError as exc:
            if worker:
                await self._stop(worker)
            raise EvaluationError("evaluation_timeout") from exc
        except asyncio.CancelledError:
            if worker:
                await self._stop(worker)
            raise
        except (EvaluationError, OSError, ValueError, ConnectionError) as exc:
            if worker:
                await self._stop(worker)
            if isinstance(exc, EvaluationError):
                raise
            raise EvaluationError("evaluation_worker_failed") from exc
        finally:
            if worker:
                self._available.put_nowait(worker)

    async def close(self) -> None:
        """Kill and reap only the workers belonging to this controller runtime."""
        self._closed = True
        await asyncio.gather(*(self._stop(worker) for worker in self._workers))
