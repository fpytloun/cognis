"""Contract for running a schedule's leading deterministic steps before a task exists.

A schedule with ``precheck`` enabled runs the leading deterministic steps of its
own workflow (``tool_call``, ``program``, ``condition``, ``complete``) when it
fires. The scheduler creates a task only when execution would reach a step a
task has to run; that task starts at that step with the precheck's outputs, so
it never repeats them. A precheck that ends in a silent, completed ``complete``
step is an idle fire: the scheduler records it on the schedule and creates no
task.

The workflow engine owns step execution (``WorkflowEngine.run_schedule_precheck``);
the scheduler owns the fire, its durable precheck state and the task it creates.
One precheck per schedule runs at a time: the scheduler holds the schedule's
fire lease for the whole precheck.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from cognis.models.task import TaskModel
from cognis.models.workflow import Workflow, WorkflowState


@dataclass(frozen=True)
class PrecheckIdle:
    """The precheck ended in a silent, completed ``complete`` step."""

    summary: str
    # The latest ``outputs.next_wake_at`` a precheck step returned: fire again by then.
    next_wake_at: datetime | None = None


@dataclass(frozen=True)
class PrecheckWork:
    """A task must run, starting from this pinned and seeded workflow state.

    The state equals what the task's own run of the same steps would have
    produced at that point; its ``current_step_index`` names the first step the
    task runs.
    """

    workflow_state: WorkflowState
    summary: str
    next_wake_at: datetime | None = None


PrecheckOutcome = PrecheckIdle | PrecheckWork


class PrecheckError(Exception):
    """A precheck failed before reaching a decision; the fire creates no task.

    ``code`` is a short stable identifier and ``message`` a bounded, single-line,
    content-free description safe to show on the schedule.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class PrecheckRunner(Protocol):
    """Run a schedule fire's precheck.

    ``task`` is the in-memory model of the task the fire would create, with its
    reserved ``task_id``; it is never persisted by the runner. ``trigger_context``
    is the fire's ``task.trigger`` render context. ``attempt`` counts precheck
    runs of this fire, starting at 1. The runner awaits ``before_write`` before
    it dispatches any call that may write; once that returned, an interrupted
    precheck of this fire is never run again.
    """

    async def __call__(
        self,
        *,
        task: TaskModel,
        workflow: Workflow,
        trigger_context: dict[str, str],
        fire_id: str,
        attempt: int,
        before_write: Callable[[], Awaitable[None]],
    ) -> PrecheckOutcome: ...
