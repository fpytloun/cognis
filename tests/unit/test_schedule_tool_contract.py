"""Contract for schedule definition fields exposed to agents."""

from cognis.tools.builtin.schedule import _BASE_SCHEMA, MANAGE_SCHEDULES_TOOL


def test_schedule_definition_fields_are_exposed_on_create_and_update() -> None:
    # Fields consumed by the create and update handlers, including their
    # timing, delivery, template and enum validation paths.
    accepted_fields = {
        "name",
        "description",
        "schedule_type",
        "cron_expr",
        "interval_seconds",
        "one_shot_at",
        "timezone",
        "agent_id",
        "agent_profile_id",
        "workflow_id",
        "project_id",
        "task_title",
        "task_description",
        "task_priority",
        "enabled",
        "delivery_mode",
        "delivery_target",
        "expected_output",
        "completion_mode_family",
        "allow_silent_completion",
        "on_finish_instructions",
        "max_concurrent_runs",
        "delete_after_run",
        "retry_failed_tasks",
        "fail_paused_task_on_next_fire",
        "precheck",
        "trigger_lineages",
        "interaction_mode_override",
        "session_policy",
        "vars",
    }
    operations = {op.operation: op for op in MANAGE_SCHEDULES_TOOL.native_operations}
    definition_fields = _BASE_SCHEMA["properties"].keys() - {
        "action",
        "schedule_id",
        "include_definition",
    }
    assert accepted_fields == definition_fields
    for action in ("create", "update"):
        assert accepted_fields <= operations[action].input_schema["properties"].keys()
