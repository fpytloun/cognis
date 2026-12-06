"""Private process-pool protocol. Input and output are bounded JSON lines."""

from __future__ import annotations

import json
import resource
import sys


def main() -> None:
    """Apply a whole-process ceiling before importing any analytics engine."""
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Bounds scratch disk: no file the worker writes (spill, a written source) may
    # outgrow the 128 MB source limit by much before the process is stopped.
    resource.setrlimit(resource.RLIMIT_FSIZE, (160 * 1024**2, 160 * 1024**2))
    from duckdb import OutOfMemoryException

    from cognis.core.evaluation_runtime import PASSED_ERRORS
    from cognis.core.rich_evaluation import evaluate_job, result_limit
    from cognis.data_sql import SQL_ERRORS, SQLError, SQLUserError

    while line := sys.stdin.buffer.readline(32_000_001):
        if len(line) > 32_000_000 or not line.endswith(b"\n"):
            return
        try:
            job = json.loads(line)
            value = evaluate_job(job)
            output = json.dumps({"value": value}, allow_nan=False, separators=(",", ":"))
            if len(output.encode()) > result_limit(job):
                output = '{"error":"evaluation_output_limit"}'
        except (MemoryError, OutOfMemoryException):
            sys.stdout.write('{"error":"evaluation_memory_limit"}\n')
            sys.stdout.flush()
            return
        except SQLUserError as exc:
            output = json.dumps({"error": str(exc), "message": exc.message})
        except SQLError as exc:
            output = json.dumps({"error": str(exc), "details": exc.details})
        except ValueError as exc:
            output = json.dumps(
                {
                    "error": str(exc)
                    if str(exc) in PASSED_ERRORS or str(exc) in SQL_ERRORS
                    else "evaluation_failed"
                }
            )
        except Exception:
            # The worker boundary deliberately hides data-bearing engine errors.
            output = '{"error":"evaluation_failed"}'
        sys.stdout.write(output + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
