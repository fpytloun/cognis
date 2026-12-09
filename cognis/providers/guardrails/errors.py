"""Content-free dependency identity for Intaris HTTP failures."""

from __future__ import annotations

import httpx

from cognis.providers.circuit_breaker import CircuitBreakerError


class IntarisDependencyError(Exception):
    """A content-free Intaris dependency failure, not an LLM provider failure."""

    operation: str
    transient: bool
    status_code: int | None = None
    admission_failure: bool = False


class IntarisHTTPError(httpx.HTTPStatusError, IntarisDependencyError):
    """An exhausted Intaris request, retaining its response and original cause."""

    def __init__(self, error: httpx.HTTPStatusError, *, operation: str) -> None:
        self.operation = operation
        self.status_code = error.response.status_code
        self.transient = self.status_code == 429 or 500 <= self.status_code < 600
        super().__init__(
            f"Intaris {operation} failed (HTTP {self.status_code}).",
            request=error.request,
            response=error.response,
        )


class IntarisTransportError(httpx.RequestError, IntarisDependencyError):
    """An exhausted Intaris transport request, without exposing its URL."""

    def __init__(self, error: httpx.RequestError, *, operation: str) -> None:
        self.operation = operation
        self.transient = True
        super().__init__(
            f"Intaris {operation} failed ({type(error).__name__}).",
            request=error.request,
        )


class IntarisCircuitBreakerError(CircuitBreakerError, IntarisDependencyError):
    """An open Intaris circuit, preserving the original breaker diagnostics."""

    operation: str

    def __init__(self, error: CircuitBreakerError, *, operation: str) -> None:
        super().__init__(
            str(error),
            name=error.name,
            state=error.state,
            retry_after_seconds=error.retry_after_seconds,
            operation=operation,
            last_error_type=error.last_error_type,
            last_failure_at=error.last_failure_at,
        )
        self.operation = operation
        self.transient = True


class IntarisRecoveryTimeout(IntarisDependencyError):
    """Intaris stayed unavailable for a turn's whole in-place recovery wait."""

    def __init__(self, *, operation: str, waited_seconds: int) -> None:
        self.operation = operation
        self.transient = True
        super().__init__(f"Intaris stayed unavailable during {operation} for {waited_seconds}s.")
