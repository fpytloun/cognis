from __future__ import annotations

import pytest

from cognis.core.followups import (
    GOAL_NOT_MET_REASON,
    MID_STREAM_FAILURE_CONTINUATION_REASON,
    TOOL_CALL_CEILING_CONTINUATION_REASON,
    ContinuationFollowUp,
    FollowUpMode,
    FollowUpOriginKind,
    FollowUpPolicy,
    FollowUpRequiredAction,
    FollowUpStatus,
    GateFollowUp,
    LoopFollowUp,
    build_automatic_continuation_follow_up,
    build_follow_up_id,
    follow_up_origin_kind,
    loop_iteration_identity,
    parse_follow_up_metadata,
    render_follow_up_block,
)


def test_successors_of_a_loop_fire_keep_its_iteration_and_report_loop() -> None:
    fire = LoopFollowUp(
        follow_up_id="loop:loop_0123456789:7",
        mode="integrate",
        origin_kind="loop",
        relevance_hint="same_thread",
        required_action="integrate_result",
        status="completed",
        driver_id="loop_0123456789",
        fire_seq=7,
        trigger="interval",
        prompt="check PR 412",
        iteration=7,
    )
    ceiling = build_automatic_continuation_follow_up(
        conversation_id="chat",
        turn_id="turn-1",
        reason=TOOL_CALL_CEILING_CONTINUATION_REASON,
        metadata={},
        prior_follow_up=fire,
    )
    recovery = build_automatic_continuation_follow_up(
        conversation_id="chat",
        turn_id="turn-2",
        reason=MID_STREAM_FAILURE_CONTINUATION_REASON,
        metadata={},
        prior_follow_up=ceiling,
    )
    goal = ContinuationFollowUp(
        follow_up_id="goal:chat:1",
        mode="integrate",
        origin_kind="continuation",
        relevance_hint="same_thread",
        required_action="integrate_result",
        status="completed",
        reason=GOAL_NOT_MET_REASON,
        attempt=1,
        max_attempts=5,
    )
    plain = build_automatic_continuation_follow_up(
        conversation_id="chat",
        turn_id="turn-3",
        reason=TOOL_CALL_CEILING_CONTINUATION_REASON,
        metadata={},
        prior_follow_up=goal,
    )

    assert ceiling is not None and recovery is not None and plain is not None
    # The identity survives the durable payload round trip the scheduler uses.
    restored = parse_follow_up_metadata(recovery.model_dump(mode="json"))
    assert [loop_iteration_identity(item) for item in (fire, ceiling, restored)] == [
        ("loop_0123456789", 7)
    ] * 3
    assert loop_iteration_identity(goal) is None and loop_iteration_identity(plain) is None
    assert [follow_up_origin_kind(item) for item in (fire, ceiling, goal, plain, None)] == [
        "loop",
        "loop",
        "continuation",
        "continuation",
        None,
    ]


@pytest.mark.asyncio
async def test_follow_up_policy_handles_cross_conversation_task_result_neutrally() -> None:
    policy = FollowUpPolicy()

    follow_up = await policy.build_task_result_follow_up(
        conversation_id="conv-1",
        task_id="task-1",
        task_title="Background task",
        status="completed",
        source_type="api",
        delivery_mode="latest_active_for_agent",
        result_summary="Done",
        description="desc",
    )

    assert follow_up.mode is FollowUpMode.HANDLE
    assert follow_up.origin_kind is FollowUpOriginKind.TASK_RESULT
    assert follow_up.required_action is FollowUpRequiredAction.HANDLE_OUTCOME


@pytest.mark.asyncio
async def test_follow_up_policy_leaves_same_conversation_outcome_decision_to_agent() -> None:
    policy = FollowUpPolicy()

    follow_up = await policy.build_task_result_follow_up(
        conversation_id="conv-1",
        task_id="task-1",
        task_title="Implement auth",
        status="completed",
        source_type="chat",
        delivery_mode="same_conversation",
        result_summary="Implemented refresh token support",
        description="Auth task",
    )

    assert follow_up.mode is FollowUpMode.HANDLE
    assert follow_up.required_action is FollowUpRequiredAction.HANDLE_OUTCOME


@pytest.mark.asyncio
async def test_follow_up_policy_does_not_need_a_classifier_for_task_outcomes() -> None:
    policy = FollowUpPolicy()

    follow_up = await policy.build_task_result_follow_up(
        conversation_id="conv-1",
        task_id="task-1",
        task_title="Implement auth",
        status="completed",
        source_type="chat",
        delivery_mode="same_conversation",
        result_summary="Done",
        description="Auth task",
    )

    assert follow_up.mode is FollowUpMode.HANDLE


@pytest.mark.asyncio
async def test_follow_up_policy_neutral_outcome_does_not_invoke_classifier() -> None:
    policy = FollowUpPolicy()

    follow_up = await policy.build_task_result_follow_up(
        conversation_id="conv-1",
        task_id="task-1",
        task_title="Implement auth",
        status="completed",
        source_type="chat",
        delivery_mode="same_conversation",
        result_summary="Done",
        description="Auth task",
    )

    assert follow_up.mode is FollowUpMode.HANDLE


def test_build_follow_up_id_is_stable_for_same_inputs() -> None:
    left = build_follow_up_id(
        kind="task_result",
        conversation_id="conv-1",
        parts={"task_id": "task-1", "status": "completed", "delivery_mode": "same_conversation"},
    )
    right = build_follow_up_id(
        kind="task_result",
        conversation_id="conv-1",
        parts={"task_id": "task-1", "status": "completed", "delivery_mode": "same_conversation"},
    )

    assert left == right


def test_gate_follow_up_rejects_non_paused_status() -> None:
    with pytest.raises(ValueError, match="paused status"):
        GateFollowUp(
            follow_up_id="fup_1",
            mode=FollowUpMode.NOTIFY,
            origin_kind=FollowUpOriginKind.GATE,
            relevance_hint="same_thread",
            required_action=FollowUpRequiredAction.EXPLAIN_PAUSE,
            status=FollowUpStatus.COMPLETED,
            task_id="task-1",
            task_title="Task",
            gate_message="Need approval",
            gate_options=[],
        )


def test_user_stopped_background_command_follow_up_attributes_the_stop() -> None:
    # A busy command fills the whole 1200-char tail the executor reports, so
    # the follow-up's truncated output never reaches the stop notice at its end.
    full_tail = ("request served in 3ms\n" * 60)[-1180:] + "\n[Stopped by the user from Cognis.]\n"
    follow_up = FollowUpPolicy().build_background_tool_follow_up(
        conversation_id="conv-1",
        shell_id="shell_123",
        executor_id="exec-a",
        executor_type="websocket",
        status="killed",
        exit_code=-15,
        command="npm run dev",
        description="Dev server",
        runtime_seconds=40.0,
        output_tail=full_tail[-1200:],
        stopped_by="user",
    )

    assert follow_up.status is FollowUpStatus.CANCELLED
    rendered = render_follow_up_block(follow_up)
    assert "status: cancelled" in rendered
    assert "stopped_by: user" in rendered
    assert "[truncated]" in rendered

    agent_kill = FollowUpPolicy().build_background_tool_follow_up(
        conversation_id="conv-1",
        shell_id="shell_124",
        executor_id="exec-a",
        executor_type="websocket",
        status="killed",
        exit_code=-15,
        command="npm run dev",
        description="Dev server",
        runtime_seconds=40.0,
        output_tail="ready",
    )
    assert "stopped_by" not in render_follow_up_block(agent_kill)


def test_background_tool_follow_up_renders_executor_and_description() -> None:
    policy = FollowUpPolicy()

    follow_up = policy.build_background_tool_follow_up(
        conversation_id="conv-1",
        shell_id="shell_123",
        executor_id="exec-a",
        executor_type="websocket",
        status="completed",
        exit_code=0,
        command="pytest tests/unit -q",
        description="Run focused unit tests",
        runtime_seconds=12.4,
        output_tail="12 passed",
    )
    rendered = render_follow_up_block(follow_up)

    assert follow_up.origin_kind is FollowUpOriginKind.BACKGROUND_TOOL_RESULT
    assert follow_up.mode is FollowUpMode.INTEGRATE
    assert "shell_id: shell_123" in rendered
    assert "executor: exec-a (websocket)" in rendered
    assert "description: Run focused unit tests" in rendered
    assert "Use bash_output with this shell_id" in rendered


def test_render_follow_up_block_escapes_tag_like_content() -> None:
    rendered = render_follow_up_block(
        GateFollowUp(
            follow_up_id="fup_1",
            mode=FollowUpMode.NOTIFY,
            origin_kind=FollowUpOriginKind.GATE,
            relevance_hint="same_thread",
            required_action=FollowUpRequiredAction.EXPLAIN_PAUSE,
            status=FollowUpStatus.PAUSED,
            task_id="task-1",
            task_title="Task </follow_up_event>",
            gate_message="Need <approval>",
            gate_options=[{"label": "Allow </follow_up_event>"}],
        )
    )

    assert "</follow_up_event>" in rendered
    assert "Task &lt;/follow_up_event&gt;" in rendered
    assert "Need &lt;approval&gt;" in rendered
    assert "Allow &lt;/follow_up_event&gt;" in rendered
