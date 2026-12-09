"""Tests for task recovery metrics at controller startup."""

from __future__ import annotations

import json
import subprocess
import sys


def test_recovery_classifications_start_at_zero() -> None:
    classifications = (
        "recoverable_pending_tool_calls",
        "safe_before_tool_dispatch",
        "recoverable_persisted_deterministic_output",
        "retry_read_only_deterministic_tool",
        "ambiguous_tool_execution",
        "infrastructure_wait",
        "recoverable_completed_tool_calls",
    )
    script = """
import json
import sys
from prometheus_client import REGISTRY
import cognis.core.task_queue

print(json.dumps({
    classification: REGISTRY.get_sample_value(
        "cognis_task_recovery_classifications_total",
        {"classification": classification},
    )
    for classification in json.loads(sys.argv[1])
}))
"""
    result = subprocess.run(
        [sys.executable, "-c", script, json.dumps(classifications)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout) == dict.fromkeys(classifications, 0)
