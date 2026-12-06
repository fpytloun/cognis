"""Lineage and runaway limits for tasks created from task steps.

A task created by a primary agent's task step records its parent as
``source_type="task"`` and ``source_ref=<parent task_id>``. The limits below
keep a step, a schedule or a chain of tasks from creating tasks without end.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from cognis.store.queries import count_tasks_by_source, get_task

TASK_SOURCE_TYPE = "task"
# Deepest allowed child: root task -> 1 -> 2 -> 3.
MAX_TASK_LINEAGE_DEPTH = 3
# Tasks one task may create over its whole life, all attempts included.
MAX_CHILD_TASKS_PER_TASK = 10


async def child_task_admission_error(
    session: AsyncSession, *, parent_task_id: str, owner_email: str
) -> dict[str, object] | None:
    """Return a readable tool error when the parent task may not create another task."""

    depth = 0
    current = await get_task(session, parent_task_id)
    # The chain cannot be longer than the limit, so the walk stays bounded
    # even for a corrupted (cyclic) chain.
    while (
        current is not None
        and current.source_type == TASK_SOURCE_TYPE
        and current.source_ref
        and depth <= MAX_TASK_LINEAGE_DEPTH
    ):
        depth += 1
        current = await get_task(session, current.source_ref)
    if depth + 1 > MAX_TASK_LINEAGE_DEPTH:
        return {
            "status": "error",
            "code": "task_lineage_depth_exceeded",
            "message": (
                f"This task is already {depth} levels below the task that started the chain; "
                f"tasks created from task steps may nest at most {MAX_TASK_LINEAGE_DEPTH} "
                "levels. Do the work in this step or report it instead."
            ),
        }
    created = await count_tasks_by_source(
        session,
        created_by=owner_email,
        source_type=TASK_SOURCE_TYPE,
        source_ref=parent_task_id,
    )
    if created >= MAX_CHILD_TASKS_PER_TASK:
        return {
            "status": "error",
            "code": "task_children_limit_reached",
            "message": (
                f"This task has already created {created} tasks, the limit is "
                f"{MAX_CHILD_TASKS_PER_TASK}. Do not create more tasks from it."
            ),
        }
    return None
