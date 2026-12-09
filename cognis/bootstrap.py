"""Bootstrap services for filesystem, keys, database, and default settings."""

from __future__ import annotations

import base64
import os
import secrets
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, cast

import sqlalchemy as sa
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from cognis.config import CognisConfig
from cognis.core.system_skills import SYSTEM_SKILL_DEFAULTS, get_system_skill_default
from cognis.logging import get_logger
from cognis.ownership import SYSTEM_USER_EMAIL
from cognis.settings_schema import DEFAULT_SETTINGS
from cognis.store.audio_schema import ensure_audio_job_plans, ensure_audio_job_warnings
from cognis.store.binary_transfer_schema import ensure_binary_transfer_schema
from cognis.store.database import create_engine, create_session_factory
from cognis.store.hook_schema import ensure_hook_activation_boundary, ensure_hook_handoff
from cognis.store.migrations.compat import normalize_legacy_profile_override_revision
from cognis.store.models import Base, Setting
from cognis.store.queries import (
    count_users,
    create_skill_version,
    get_next_version_number,
    get_skill_version,
    insert_row_if_absent,
    set_current_version,
)
from cognis.store.schema import validate_schema
from cognis.store.video_schema import ensure_video_error_message
from cognis.tools.skill_parser import compute_content_hash

logger = get_logger(__name__)


def _as_connection(sync_conn: object) -> Connection:
    return cast(Connection, sync_conn)


def _model_table(model: type[Base]) -> sa.Table:
    return cast(sa.Table, model.__table__)


def _create_model_table(model: type[Base], sync_conn: object) -> None:
    _model_table(model).create(bind=_as_connection(sync_conn), checkfirst=True)


_BUILTIN_MANAGEMENT_SKILLS: Final[list[dict[str, object]]] = list(SYSTEM_SKILL_DEFAULTS.values())


class SetupTokenManager:
    """In-memory one-time setup token store."""

    def __init__(self) -> None:
        self._token: str | None = None
        self._expires_at: datetime | None = None

    def issue(self) -> str:
        self._token = secrets.token_urlsafe(32)
        self._expires_at = datetime.now(UTC) + timedelta(minutes=15)
        return self._token

    def validate(self, token: str) -> bool:
        if self._token is None or self._expires_at is None:
            return False
        if datetime.now(UTC) > self._expires_at:
            return False
        return secrets.compare_digest(self._token, token)

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = None


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_bytes(data)
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        logger.warning("Could not set file permissions", extra={"extra_data": {"path": str(path)}})
    tmp_path.replace(path)


def ensure_data_dir(config: CognisConfig) -> None:
    """Create required filesystem paths."""
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.jwt_private_key_path.parent.mkdir(parents=True, exist_ok=True)


def ensure_jwt_keypair(config: CognisConfig) -> None:
    """Generate ES256 keypair if missing or incomplete.

    When ``config.require_external_crypto`` is True, raise instead of
    generating — production deployments must supply pre-generated keys.
    """
    private_exists = config.jwt_private_key_path.exists()
    public_exists = config.jwt_public_key_path.exists()
    if private_exists and public_exists:
        return

    if config.require_external_crypto:
        missing = []
        if not private_exists:
            missing.append(str(config.jwt_private_key_path))
        if not public_exists:
            missing.append(str(config.jwt_public_key_path))
        msg = (
            "COGNIS_REQUIRE_EXTERNAL_CRYPTO is enabled but JWT key files "
            f"are missing: {', '.join(missing)}. "
            "Mount pre-generated keys or disable the flag for local dev."
        )
        raise RuntimeError(msg)

    private_key = ec.generate_private_key(ec.SECP256R1())
    private_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    _write_bytes_atomic(config.jwt_private_key_path, private_bytes)
    _write_bytes_atomic(config.jwt_public_key_path, public_bytes)


def ensure_secrets_key(config: CognisConfig) -> None:
    """Generate AES-256-GCM key if missing.

    When ``config.require_external_crypto`` is True, raise instead of
    generating.
    """
    if config.secrets_key_path.exists():
        return

    if config.require_external_crypto:
        msg = (
            "COGNIS_REQUIRE_EXTERNAL_CRYPTO is enabled but secrets key "
            f"is missing: {config.secrets_key_path}. "
            "Mount a pre-generated key or disable the flag for local dev."
        )
        raise RuntimeError(msg)

    _write_bytes_atomic(config.secrets_key_path, base64.urlsafe_b64encode(os.urandom(32)))


async def run_schema_bootstrap(engine: AsyncEngine) -> None:
    """Create schema directly for MVP before/alongside Alembic use."""

    from cognis.store.app_channels import ensure_app_channels
    from cognis.store.app_contact_schema import ensure_app_contact_schema, repair_app_contact_titles
    from cognis.store.executor_tool_names_schema import ensure_executor_observed_tool_names
    from cognis.store.task_outcome_schema import ensure_task_outcome_schema
    from cognis.store.usage.schema import ensure_usage_schema

    is_postgresql = engine.dialect.name == "postgresql"
    async with engine.begin() as conn:
        await conn.run_sync(normalize_legacy_profile_override_revision)
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(ensure_usage_schema)
        await conn.run_sync(ensure_binary_transfer_schema)
        await conn.run_sync(ensure_video_error_message)
        await conn.run_sync(ensure_audio_job_warnings)
        await conn.run_sync(ensure_audio_job_plans)
        await conn.run_sync(ensure_hook_activation_boundary)
        await conn.run_sync(ensure_hook_handoff)
        await conn.run_sync(_ensure_session_lifecycle_columns)
        await conn.run_sync(_ensure_delegate_lineage_column)
        await conn.run_sync(_ensure_session_compaction_columns)
        await conn.run_sync(_ensure_session_activity_scope_column)
        await conn.run_sync(_ensure_task_source_session_column)
        await conn.run_sync(_ensure_api_key_columns)
        await conn.run_sync(_ensure_agent_capabilities_column)
        await conn.run_sync(_ensure_agent_sync_metadata_column)
        await conn.run_sync(_ensure_provider_is_default_column)
        await conn.run_sync(_ensure_llm_provider_owner_schema)
        await conn.run_sync(_ensure_active_session_id_column)
        await conn.run_sync(_ensure_task_expected_output_column)
        await conn.run_sync(_ensure_step_run_conversation_id_column)
        await conn.run_sync(_ensure_agent_type_columns)
        await conn.run_sync(_ensure_user_management_columns)
        await conn.run_sync(_ensure_conversation_last_read_at)
        await conn.run_sync(_ensure_conversation_active_executor_id)
        await conn.run_sync(_ensure_task_active_executor_id)
        await conn.run_sync(_ensure_active_executor_lifecycle_columns)
        await conn.run_sync(_ensure_executor_pin_stage3_schema)
        await conn.run_sync(_ensure_avatar_image_id_column)
        await conn.run_sync(_ensure_executor_runtime_state_columns)
        await conn.run_sync(_ensure_executor_token_version_column)
        await conn.run_sync(ensure_executor_observed_tool_names)
        await conn.run_sync(_ensure_skill_versioning_columns)
        await conn.run_sync(_ensure_skill_linked_tools_column)
        await conn.run_sync(_ensure_skill_decomposition_columns)
        await conn.run_sync(_ensure_skill_system_column)
        await conn.run_sync(_ensure_schedule_extended_columns)
        await conn.run_sync(_ensure_conversation_title_source_column)
        await conn.run_sync(_ensure_conversation_title_retry_column)
        await conn.run_sync(_ensure_conversation_starred_at_column)
        await conn.run_sync(_ensure_conversation_sidebar_activity_index)
        await conn.run_sync(_ensure_mcp_server_headers_column)
        await conn.run_sync(_ensure_mcp_oauth_schema)
        await conn.run_sync(_ensure_system_override_tables)
        await conn.run_sync(_ensure_task_execution_paths)
        await conn.run_sync(_ensure_task_completion_delivery_columns)
        await conn.run_sync(ensure_task_outcome_schema)
        await conn.run_sync(_ensure_task_interaction_override_columns)
        await conn.run_sync(_ensure_step_profile_reference_columns)
        await conn.run_sync(_ensure_task_escalation_timeout_column)
        await conn.run_sync(_ensure_task_creator_agent_column)
        await conn.run_sync(_ensure_workflow_creation_origin)
        await conn.run_sync(_ensure_configuring_agent_columns)
        await conn.run_sync(_ensure_task_session_policy_column)
        await conn.run_sync(_ensure_task_control_conversation_column)
        await conn.run_sync(_ensure_conversation_lineage_columns)
        await conn.run_sync(_ensure_work_projection_tables)
        if not is_postgresql:
            await conn.run_sync(_ensure_work_call_state_index)
        await conn.run_sync(_ensure_task_board_indexes)
        await conn.run_sync(_ensure_notification_attention_columns)
        await conn.run_sync(_ensure_notification_inbox)
        await conn.run_sync(_ensure_agent_profile_columns)
        await conn.run_sync(_ensure_session_runtime_override_columns)
        await conn.run_sync(_ensure_managed_conversation_lineage)
        await conn.run_sync(_ensure_managed_channel_foundation)
        await conn.run_sync(_ensure_channel_observed_targets)
        await conn.run_sync(_ensure_managed_channel_lifecycle_columns)
        await conn.run_sync(_ensure_managed_channel_resume_columns)
        await conn.run_sync(_ensure_managed_channel_fence_columns)
        await conn.run_sync(_ensure_group_context_columns)
        await conn.run_sync(_ensure_step_run_execution_paths)
        await conn.run_sync(_ensure_deliverables_table)
        await conn.run_sync(_ensure_step_run_deliverable_columns)
        await conn.run_sync(_ensure_step_run_runtime_info_column)
        await conn.run_sync(_ensure_canonical_chart_payloads)
        await conn.run_sync(_ensure_workflow_lifecycle_columns)
        await conn.run_sync(_ensure_system_agent_override_columns)
        await conn.run_sync(_ensure_agent_grants_table)
        await conn.run_sync(_ensure_agent_grant_overrides_column)
        await conn.run_sync(_ensure_harness_recovery_tables)
        await conn.run_sync(_ensure_tool_classification_table)
        await conn.run_sync(_ensure_tool_classification_override_table)
        await conn.run_sync(_ensure_browser_sessions_table)
        await conn.run_sync(_ensure_native_sessions_table)
        await conn.run_sync(_ensure_mfa_tables)
        await conn.run_sync(_ensure_user_auth_version)
        await conn.run_sync(_ensure_session_auth_versions)
        await conn.run_sync(_ensure_push_subscriptions_table)
        await conn.run_sync(_ensure_channel_preferred_delivery_column)
        await conn.run_sync(_ensure_projects_tables)
        await conn.run_sync(_ensure_project_links_workflows_grants)
        await conn.run_sync(_ensure_project_collaboration_schema)
        await conn.run_sync(_ensure_step_history_columns)
        await conn.run_sync(_ensure_task_comments_table)
        await conn.run_sync(_ensure_tts_cache_table)
        await conn.run_sync(_ensure_knowledgebase_schema)
        from cognis.store.artifact_access_schema import ensure_artifact_access_schema

        await conn.run_sync(ensure_artifact_access_schema)
        from cognis.store.content_revision_schema import ensure_content_revision_schema

        await conn.run_sync(ensure_content_revision_schema)
        from cognis.store.content_metadata_schema import ensure_content_metadata

        await conn.run_sync(ensure_content_metadata)
        from cognis.store.content_trash_schema import (
            ensure_chat_attachments,
            ensure_content_trash,
            ensure_trash_chat_flag,
            mark_chat_attachments_backfilled_if_new,
        )

        await conn.run_sync(ensure_content_trash)
        await conn.run_sync(ensure_chat_attachments)
        await conn.run_sync(ensure_trash_chat_flag)
        await conn.run_sync(mark_chat_attachments_backfilled_if_new)
        from cognis.store.content_lifecycle_rules_schema import ensure_content_lifecycle_rules

        await conn.run_sync(ensure_content_lifecycle_rules)
        from cognis.store.project_agent_sharing_schema import ensure_project_agent_sharing

        await conn.run_sync(ensure_project_agent_sharing)
        from cognis.store.palette_indexes import (
            ensure_palette_indexes,
            ensure_palette_task_run_index,
        )

        if not is_postgresql:
            await conn.run_sync(ensure_palette_indexes)
            await conn.run_sync(ensure_palette_task_run_index)
        await conn.run_sync(_ensure_todos_tables)
        await conn.run_sync(_ensure_local_model_runtime_columns)
        await conn.run_sync(_ensure_local_model_byte_counter_types)
        await conn.run_sync(_ensure_local_model_provider_columns)
        await conn.run_sync(_ensure_channel_delivery_progress_columns)
        await conn.run_sync(_ensure_channel_delivery_route_release_columns)
        await conn.run_sync(_ensure_coordination_leases_table)
        await conn.run_sync(_ensure_controller_instances_table)
        await conn.run_sync(_ensure_direct_turn_requests_table)
        await conn.run_sync(_ensure_schedule_fires_table)
        await conn.run_sync(_ensure_schedule_precheck)
        await conn.run_sync(_ensure_schedule_triggers)
        await conn.run_sync(_ensure_artifact_tool_output_manifest)
        await conn.run_sync(_ensure_storage_stored_bytes)
        await conn.run_sync(_ensure_channel_recipient_intents_table)
        await conn.run_sync(ensure_app_channels)
        await conn.run_sync(ensure_app_contact_schema)
        await conn.run_sync(repair_app_contact_titles)
        from cognis.store.feedback_safety_v1 import install_feedback_safety

        await conn.run_sync(install_feedback_safety)
        from cognis.store.document_sharing_schema import ensure_document_sharing

        await conn.run_sync(ensure_document_sharing)
        from cognis.store.document_drafts_schema import ensure_document_drafts

        await conn.run_sync(ensure_document_drafts)
        from cognis.store.deliverable_actions_schema import ensure_deliverable_actions

        await conn.run_sync(ensure_deliverable_actions)
        from cognis.store.conversation_drivers_schema import ensure_conversation_drivers

        await conn.run_sync(ensure_conversation_drivers)
        await conn.run_sync(_remove_retired_settings)
        if not is_postgresql:
            await conn.run_sync(_ensure_work_load_indexes)

    if is_postgresql:
        async with engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.run_sync(_ensure_work_call_state_index)
            await conn.run_sync(_ensure_work_load_indexes)
            await conn.run_sync(ensure_palette_indexes, concurrently=True)
            await conn.run_sync(ensure_palette_task_run_index, concurrently=True)


def _ensure_coordination_leases_table(sync_conn: object) -> None:
    from cognis.store.models import CoordinationLeaseRow

    cast(Any, CoordinationLeaseRow.__table__).create(bind=sync_conn, checkfirst=True)


def _ensure_notification_inbox(sync_conn: object) -> None:
    """Create the informational inbox idempotently on existing installations."""
    from cognis.store.models import InboxNotificationRow

    cast(Any, InboxNotificationRow.__table__).create(sync_conn, checkfirst=True)


def _ensure_notification_attention_columns(sync_conn: object) -> None:
    """Add attention-action notification columns during normal bootstrap."""

    inspector = cast(Any, inspect(sync_conn))
    if "notifications" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("notifications")}
    execute = sync_conn.execute  # type: ignore[attr-defined]
    if "revision" not in columns:
        execute(text("ALTER TABLE notifications ADD COLUMN revision BIGINT NOT NULL DEFAULT 1"))
    if "expires_at" not in columns:
        timestamp_type = (
            "TIMESTAMP WITH TIME ZONE"
            if sync_conn.dialect.name == "postgresql"  # type: ignore[attr-defined]
            else "TIMESTAMP"
        )
        execute(text(f"ALTER TABLE notifications ADD COLUMN expires_at {timestamp_type}"))
    indexes = {index["name"] for index in inspector.get_indexes("notifications")}
    if "ix_notifications_user_task_status" not in indexes:
        execute(
            text(
                "CREATE INDEX ix_notifications_user_task_status "
                "ON notifications (user_email, task_id, status)"
            )
        )


def _ensure_session_runtime_override_columns(sync_conn: object) -> None:
    """Add authoritative interactive runtime selection columns."""

    inspector = cast(Any, inspect(sync_conn))
    if "sessions" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("sessions")}
    execute = sync_conn.execute  # type: ignore[attr-defined]
    definitions = {
        "model_override": "VARCHAR",
        "model_override_provider_id": "VARCHAR",
        "reasoning_effort_override": "VARCHAR",
        "fast_mode_override": "BOOLEAN",
        "runtime_override_revision": "BIGINT NOT NULL DEFAULT 0",
    }
    for name, definition in definitions.items():
        if name not in columns:
            execute(text(f"ALTER TABLE sessions ADD COLUMN {name} {definition}"))


def _ensure_controller_instances_table(sync_conn: object) -> None:
    from cognis.store.models import ControllerInstanceRow

    cast(Any, ControllerInstanceRow.__table__).create(bind=sync_conn, checkfirst=True)


def _ensure_direct_turn_requests_table(sync_conn: object) -> None:
    from cognis.store.models import DirectTurnRequestRow

    cast(Any, DirectTurnRequestRow.__table__).create(bind=sync_conn, checkfirst=True)


# Settings without a reader any more; migrations 194 and 212 delete the same rows.
_RETIRED_SETTING_KEYS = ("session.compaction_threshold", "content.lifecycle_min_age_days")


def _remove_retired_settings(sync_conn: object) -> None:
    from cognis.store.models import Setting

    table = cast(Any, Setting.__table__)
    cast(Any, sync_conn).execute(table.delete().where(table.c.key.in_(_RETIRED_SETTING_KEYS)))


def _ensure_schedule_fires_table(sync_conn: object) -> None:
    from cognis.store.models import (
        ChannelAccountOperationRow,
        ScheduleCatchupStateRow,
        ScheduleFireRow,
    )

    cast(Any, ScheduleFireRow.__table__).create(bind=sync_conn, checkfirst=True)
    cast(Any, ScheduleCatchupStateRow.__table__).create(bind=sync_conn, checkfirst=True)
    cast(Any, ChannelAccountOperationRow.__table__).create(bind=sync_conn, checkfirst=True)


def _ensure_schedule_triggers(sync_conn: object) -> None:
    """Add schedule artifact triggers and the pending re-check (migration 204)."""
    connection = _as_connection(sync_conn)
    columns = {column["name"] for column in cast(Any, inspect(connection)).get_columns("schedules")}
    timestamp = (
        "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "TIMESTAMP"
    )
    for name, ddl in (("trigger_lineages", "JSON"), ("recheck_requested_at", timestamp)):
        if name not in columns:
            connection.execute(text(f"ALTER TABLE schedules ADD COLUMN {name} {ddl}"))


def _ensure_artifact_tool_output_manifest(sync_conn: object) -> None:
    """Add the tool-output anchor manifest and call-ID index (migration 205)."""
    connection = _as_connection(sync_conn)
    inspector = cast(Any, inspect(connection))
    if "artifacts" not in inspector.get_table_names():
        return
    if "anchor_manifest" not in {column["name"] for column in inspector.get_columns("artifacts")}:
        connection.execute(text("ALTER TABLE artifacts ADD COLUMN anchor_manifest JSON"))
    if "ix_artifacts_source_call" not in {
        index["name"] for index in inspector.get_indexes("artifacts")
    }:
        connection.execute(
            text("CREATE INDEX ix_artifacts_source_call ON artifacts (source_tool_call_id)")
        )


def _ensure_storage_stored_bytes(sync_conn: object) -> None:
    """Add stored-byte columns and the snapshot scope index (migration 206).

    ``create_all`` creates ``storage_usage_daily`` itself on databases without it.
    """
    connection = _as_connection(sync_conn)
    inspector = cast(Any, inspect(connection))
    tables = set(inspector.get_table_names())
    for table in ("artifacts", "deliverables"):
        if table not in tables:
            continue
        if "stored_bytes" not in {column["name"] for column in inspector.get_columns(table)}:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN stored_bytes BIGINT"))
    if "storage_usage_daily" in tables and "ix_storage_usage_daily_scope" not in {
        index["name"] for index in inspector.get_indexes("storage_usage_daily")
    }:
        connection.execute(
            text(
                "CREATE INDEX ix_storage_usage_daily_scope "
                "ON storage_usage_daily (scope_kind, scope_id, day)"
            )
        )


def _ensure_schedule_precheck(sync_conn: object) -> None:
    """Add schedule precheck state and the idle fire status (migration 203)."""
    connection = _as_connection(sync_conn)
    inspector = cast(Any, inspect(connection))
    schedule_columns = {column["name"] for column in inspector.get_columns("schedules")}
    timestamp = (
        "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "TIMESTAMP"
    )
    for name, ddl in (
        ("precheck", "BOOLEAN NOT NULL DEFAULT false"),
        ("last_checked_at", timestamp),
        ("last_check_outcome", "VARCHAR"),
        ("last_check_summary", "TEXT"),
        ("consecutive_check_errors", "INTEGER NOT NULL DEFAULT 0"),
        ("idle_checks_since_run", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in schedule_columns:
            connection.execute(text(f"ALTER TABLE schedules ADD COLUMN {name} {ddl}"))
    if "precheck" not in {column["name"] for column in inspector.get_columns("schedule_fires")}:
        connection.execute(text("ALTER TABLE schedule_fires ADD COLUMN precheck JSON"))
    status_check = next(
        (
            check["sqltext"]
            for check in inspector.get_check_constraints("schedule_fires")
            if check["name"] == "ck_schedule_fires_status"
        ),
        None,
    )
    if status_check is None or "'idle'" in status_check:
        return
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    # SQLite rebuilds the table to change a check constraint, dropping its triggers.
    triggers = (
        list(
            connection.execute(
                text(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' "
                    "AND tbl_name='schedule_fires' AND sql IS NOT NULL"
                )
            ).scalars()
        )
        if connection.dialect.name == "sqlite"
        else []
    )
    with Operations(MigrationContext.configure(connection)).batch_alter_table(
        "schedule_fires"
    ) as batch:
        batch.drop_constraint("ck_schedule_fires_status", type_="check")
        batch.create_check_constraint(
            "ck_schedule_fires_status",
            "status IN ('claimed', 'dispatched', 'skipped', 'failed', 'idle')",
        )
    for trigger in triggers:
        connection.exec_driver_sql(trigger)


def _ensure_channel_recipient_intents_table(sync_conn: object) -> None:
    """Create explicit-recipient intent storage for fresh and older databases."""

    from cognis.store.models import ChannelRecipientIntentRow

    cast(Any, ChannelRecipientIntentRow.__table__).create(bind=sync_conn, checkfirst=True)
    inspector = cast(Any, inspect(sync_conn))
    columns = {column["name"] for column in inspector.get_columns("channel_recipient_intents")}
    execute = sync_conn.execute  # type: ignore[attr-defined]
    for column_name, ddl in (
        ("content", "TEXT NOT NULL DEFAULT ''"),
        ("conversation_id", "VARCHAR NOT NULL DEFAULT ''"),
        ("idempotency_key", "VARCHAR NOT NULL DEFAULT ''"),
        ("idempotency_scope", "VARCHAR NOT NULL DEFAULT ''"),
        ("payload_json", "JSON NOT NULL DEFAULT '{}'"),
    ):
        if column_name not in columns:
            execute(text(f"ALTER TABLE channel_recipient_intents ADD COLUMN {column_name} {ddl}"))


def _ensure_work_call_state_index(sync_conn: object) -> None:
    """Create the newest-call-state index on existing Work tables."""

    dialect_name = sync_conn.dialect.name  # type: ignore[attr-defined]
    if dialect_name != "postgresql":
        _ensure_work_call_state_index_locked(sync_conn)
        return
    lock_key = "hashtextextended('cognis:work_call_state_index:v1', 0)"
    while not bool(
        sync_conn.scalar(text(f"SELECT pg_try_advisory_lock({lock_key})"))  # type: ignore[attr-defined]
    ):
        time.sleep(0.1)
    try:
        _ensure_work_call_state_index_locked(sync_conn)
    finally:
        sync_conn.execute(text(f"SELECT pg_advisory_unlock({lock_key})"))  # type: ignore[attr-defined]


def _ensure_work_call_state_index_locked(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        indexes = inspector.get_indexes("work_records")
    except Exception:
        return
    index_name = "ix_work_records_owner_version_call_state"
    existing = next((index for index in indexes if index.get("name") == index_name), None)
    dialect_name = sync_conn.dialect.name  # type: ignore[attr-defined]
    existing_matches = False
    if existing is not None:
        columns_match = existing.get("column_names") == [
            "owner_email",
            "materializer_version",
            "materialized_at",
        ]
        sorting = dict(existing.get("column_sorting") or {})
        descending_matches = "desc" in sorting.get("materialized_at", ())
        options = dict(existing.get("dialect_options") or {})
        predicate_value = options.get(f"{dialect_name}_where")
        predicate = str(predicate_value).lower() if predicate_value is not None else ""
        predicate_matches = "call_id is not null" in predicate
        include_matches = dialect_name != "postgresql" or existing.get("include_columns") == [
            "session_id",
            "call_id",
            "is_evidence",
        ]
        existing_matches = (
            columns_match and descending_matches and predicate_matches and include_matches
        )
        if existing_matches:
            return
    if dialect_name == "postgresql":
        replacement_name = f"{index_name}_replacement"
        if existing is not None:
            sync_conn.execute(  # type: ignore[attr-defined]
                text(f"DROP INDEX CONCURRENTLY IF EXISTS {replacement_name}")
            )
            sync_conn.execute(  # type: ignore[attr-defined]
                text(
                    f"CREATE INDEX CONCURRENTLY {replacement_name} "
                    "ON work_records (owner_email, materializer_version, materialized_at DESC) "
                    "INCLUDE (session_id, call_id, is_evidence) WHERE call_id IS NOT NULL"
                )
            )
            sync_conn.execute(  # type: ignore[attr-defined]
                text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}")
            )
            sync_conn.execute(  # type: ignore[attr-defined]
                text(f"ALTER INDEX {replacement_name} RENAME TO {index_name}")
            )
            return
        sync_conn.execute(  # type: ignore[attr-defined]
            text(f"DROP INDEX CONCURRENTLY IF EXISTS {replacement_name}")
        )
        sync_conn.execute(  # type: ignore[attr-defined]
            text(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} "
                "ON work_records (owner_email, materializer_version, materialized_at DESC) "
                "INCLUDE (session_id, call_id, is_evidence) WHERE call_id IS NOT NULL"
            )
        )
        return
    if existing is not None:
        sync_conn.execute(text(f"DROP INDEX IF EXISTS {index_name}"))  # type: ignore[attr-defined]
    include = " INCLUDE (session_id, call_id, is_evidence)" if dialect_name == "postgresql" else ""
    sync_conn.execute(  # type: ignore[attr-defined]
        text(
            f"CREATE INDEX IF NOT EXISTS {index_name} "
            "ON work_records (owner_email, materializer_version, materialized_at DESC)"
            f"{include} WHERE call_id IS NOT NULL"
        )
    )


def _ensure_work_projection_tables(sync_conn: object) -> None:
    """Create the rebuildable durable Work projection tables."""

    from cognis.store.models import (
        WorkCurrentFileRow,
        WorkRecordFileRow,
        WorkRecordRow,
        WorkSessionProjectionRow,
    )

    cast(Any, WorkRecordRow.__table__).create(bind=sync_conn, checkfirst=True)
    cast(Any, WorkRecordFileRow.__table__).create(bind=sync_conn, checkfirst=True)
    cast(Any, WorkSessionProjectionRow.__table__).create(bind=sync_conn, checkfirst=True)
    cast(Any, WorkCurrentFileRow.__table__).create(bind=sync_conn, checkfirst=True)
    inspector = cast(Any, inspect(sync_conn))
    columns = {column["name"] for column in inspector.get_columns("work_records")}
    execute = sync_conn.execute  # type: ignore[attr-defined]
    timestamp_type = (
        "TIMESTAMP WITH TIME ZONE"
        if sync_conn.dialect.name == "postgresql"  # type: ignore[attr-defined]
        else "TIMESTAMP"
    )
    additions = {
        "category": "VARCHAR",
        "entity_id": "VARCHAR",
        "file_path_ids": "JSON NOT NULL DEFAULT '[]'",
        "additions": "INTEGER NOT NULL DEFAULT 0",
        "deletions": "INTEGER NOT NULL DEFAULT 0",
        "source_content_expires_at": timestamp_type,
        "source_content_scrubbed_at": timestamp_type,
    }
    for name, ddl in additions.items():
        if name not in columns:
            execute(text(f"ALTER TABLE work_records ADD COLUMN {name} {ddl}"))
    file_columns = {column["name"] for column in inspector.get_columns("work_record_files")}
    file_additions = {
        "owner_email": "VARCHAR",
        "session_id": "VARCHAR",
        "materializer_version": "VARCHAR",
        "path_generation_id": "VARCHAR NOT NULL DEFAULT ''",
        "source_seq": "BIGINT NOT NULL DEFAULT 0",
        "item_ordinal": "INTEGER NOT NULL DEFAULT 0",
        "status": "VARCHAR",
        "old_path": "TEXT",
        "old_path_id": "VARCHAR",
        "binary": "BOOLEAN NOT NULL DEFAULT FALSE",
        "generated": "BOOLEAN NOT NULL DEFAULT FALSE",
        "truncated": "BOOLEAN NOT NULL DEFAULT FALSE",
        "preview_omitted": "BOOLEAN NOT NULL DEFAULT FALSE",
    }
    for name, ddl in file_additions.items():
        if name not in file_columns:
            execute(text(f"ALTER TABLE work_record_files ADD COLUMN {name} {ddl}"))
    execute(
        text(
            """
            UPDATE work_record_files
            SET owner_email = (
                SELECT owner_email FROM work_records
                WHERE work_records.work_record_id = work_record_files.work_record_id
            ), session_id = (
                SELECT session_id FROM work_records
                WHERE work_records.work_record_id = work_record_files.work_record_id
            ), materializer_version = (
                SELECT materializer_version FROM work_records
                WHERE work_records.work_record_id = work_record_files.work_record_id
            ), source_seq = COALESCE((
                SELECT source_seq FROM work_records
                WHERE work_records.work_record_id = work_record_files.work_record_id
            ), source_seq), item_ordinal = COALESCE((
                SELECT item_ordinal FROM work_records
                WHERE work_records.work_record_id = work_record_files.work_record_id
            ), item_ordinal)
            WHERE owner_email IS NULL OR session_id IS NULL OR materializer_version IS NULL
            """
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_schedules_run_status_updated "
            "ON schedules (last_run_status, updated_at)"
        )
    )
    current_file_columns = {
        column["name"] for column in inspector.get_columns("work_current_files")
    }
    for name in ("additions", "deletions"):
        if name not in current_file_columns:
            execute(
                text(f"ALTER TABLE work_current_files ADD COLUMN {name} BIGINT NOT NULL DEFAULT 0")
            )
    projection_columns = {
        column["name"] for column in inspector.get_columns("work_session_projections")
    }
    dialect = sync_conn.dialect.name  # type: ignore[attr-defined]
    timestamp_type = "TIMESTAMP WITH TIME ZONE" if dialect == "postgresql" else "TIMESTAMP"
    projection_additions = {
        "next_head_check_at": timestamp_type,
        "record_count": "BIGINT NOT NULL DEFAULT 0",
        "evidence_record_count": "BIGINT NOT NULL DEFAULT 0",
        "mutation_count": "INTEGER NOT NULL DEFAULT 0",
        "command_count": "INTEGER NOT NULL DEFAULT 0",
        "file_count": "INTEGER NOT NULL DEFAULT 0",
        "artifact_count": "INTEGER NOT NULL DEFAULT 0",
        "deliverable_count": "INTEGER NOT NULL DEFAULT 0",
        "additions": "BIGINT NOT NULL DEFAULT 0",
        "deletions": "BIGINT NOT NULL DEFAULT 0",
        "omitted_file_count": "INTEGER NOT NULL DEFAULT 0",
        "expected_record_count": "BIGINT NOT NULL DEFAULT 0",
        "expected_record_file_count": "BIGINT NOT NULL DEFAULT 0",
    }
    for name, ddl in projection_additions.items():
        if name not in projection_columns:
            execute(text(f"ALTER TABLE work_session_projections ADD COLUMN {name} {ddl}"))
    projection_checks = inspector.get_check_constraints("work_session_projections")
    projection_counter_check = any(
        "expected_record_file_count" in str(constraint.get("sqltext") or "")
        for constraint in projection_checks
    )
    if not projection_counter_check and dialect == "sqlite":
        execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS trg_work_session_projections_cache_nonnegative_insert
                BEFORE INSERT ON work_session_projections
                WHEN NEW.record_count < 0 OR NEW.evidence_record_count < 0
                  OR NEW.mutation_count < 0 OR NEW.command_count < 0 OR NEW.file_count < 0
                  OR NEW.artifact_count < 0 OR NEW.deliverable_count < 0
                  OR NEW.additions < 0 OR NEW.deletions < 0 OR NEW.omitted_file_count < 0
                  OR NEW.expected_record_count < 0 OR NEW.expected_record_file_count < 0
                BEGIN
                    SELECT RAISE(ABORT, 'negative Work projection cache counter');
                END
                """
            )
        )
        execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS trg_work_session_projections_cache_nonnegative_update
                BEFORE UPDATE ON work_session_projections
                WHEN NEW.record_count < 0 OR NEW.evidence_record_count < 0
                  OR NEW.mutation_count < 0 OR NEW.command_count < 0 OR NEW.file_count < 0
                  OR NEW.artifact_count < 0 OR NEW.deliverable_count < 0
                  OR NEW.additions < 0 OR NEW.deletions < 0 OR NEW.omitted_file_count < 0
                  OR NEW.expected_record_count < 0 OR NEW.expected_record_file_count < 0
                BEGIN
                    SELECT RAISE(ABORT, 'negative Work projection cache counter');
                END
                """
            )
        )
    elif not projection_counter_check and dialect == "postgresql":
        execute(
            text(
                "ALTER TABLE work_session_projections "
                "DROP CONSTRAINT IF EXISTS ck_work_session_projections_nonnegative"
            )
        )
        execute(
            text(
                "ALTER TABLE work_session_projections "
                "ADD CONSTRAINT ck_work_session_projections_nonnegative CHECK ("
                "target_seq >= 0 AND covered_through_seq >= 0 AND retry_count >= 0 "
                "AND lease_fence >= 0 AND record_count >= 0 AND evidence_record_count >= 0 "
                "AND mutation_count >= 0 AND command_count >= 0 AND file_count >= 0 "
                "AND artifact_count >= 0 AND deliverable_count >= 0 AND additions >= 0 "
                "AND deletions >= 0 AND omitted_file_count >= 0 "
                "AND expected_record_count >= 0 AND expected_record_file_count >= 0)"
            )
        )
    file_indexes = {index["name"] for index in inspector.get_indexes("work_record_files")}
    for index_name in (
        "ix_work_record_files_old_path",
        "ix_work_record_files_generation_source",
    ):
        index = next(
            item for item in _model_table(WorkRecordFileRow).indexes if item.name == index_name
        )
        if index.name not in file_indexes:
            index.create(bind=_as_connection(sync_conn))
    indexes = {index["name"] for index in inspector.get_indexes("work_records")}
    index_names = [
        "ix_work_records_owner_category_order",
        "ix_work_records_owner_category_entity",
    ]
    if sync_conn.dialect.name != "postgresql":  # type: ignore[attr-defined]
        # PostgreSQL receives this large-table index through migration 141,
        # which creates it concurrently before application rollout.
        index_names.append("ix_work_records_overview_evidence")
    for index_name in index_names:
        index = next(
            item for item in _model_table(WorkRecordRow).indexes if item.name == index_name
        )
        if index.name not in indexes:
            index.create(bind=_as_connection(sync_conn))


def _ensure_work_load_indexes(sync_conn: object) -> None:
    """Create the model-declared indexes used to load Work graph data."""

    from cognis.store.models import DirectTurnRequestRow, Session, StepRun

    connection = cast(Any, sync_conn)
    is_postgresql = connection.dialect.name == "postgresql"
    inspector = None if is_postgresql else cast(Any, inspect(sync_conn))
    for table, index_names in (
        (
            _model_table(Session),
            (
                "ix_sessions_owner_conversation_activity_scope_session",
                "ix_sessions_owner_activity_scope_updated",
            ),
        ),
        (
            _model_table(StepRun),
            ("ix_step_runs_task_step_run", "ix_step_runs_session_status"),
        ),
        (
            _model_table(DirectTurnRequestRow),
            ("ix_direct_turn_requests_session_latest",),
        ),
    ):
        declared_indexes: dict[str, sa.Index] = {str(index.name): index for index in table.indexes}
        existing_indexes = (
            {}
            if inspector is None
            else {
                index["name"]: tuple(index["column_names"])
                for index in inspector.get_indexes(table.name)
            }
        )
        for index_name in index_names:
            index = declared_indexes[index_name]
            expected_columns = tuple(column.name for column in index.columns)
            if is_postgresql:
                existing = _postgresql_work_load_index(connection, index_name)
                if existing is not None and existing["valid"]:
                    if not _is_exact_postgresql_work_load_index(
                        existing,
                        table=table.name,
                        columns=expected_columns,
                    ):
                        raise RuntimeError(f"Conflicting index definition for {index_name}")
                    continue
                quote = connection.dialect.identifier_preparer.quote
                if existing is not None:
                    connection.execute(
                        text(f"DROP INDEX CONCURRENTLY IF EXISTS {quote(index_name)}")
                    )
                column_sql = ", ".join(quote(column) for column in expected_columns)
                connection.execute(
                    text(
                        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
                        f"{quote(index_name)} ON {quote(table.name)} ({column_sql})"
                    )
                )
                continue
            existing_columns = existing_indexes.get(index_name)
            if existing_columns is not None and existing_columns != expected_columns:
                raise RuntimeError(f"Conflicting index definition for {index_name}")
            if existing_columns is None:
                index.create(bind=_as_connection(sync_conn), checkfirst=True)


def _postgresql_work_load_index(
    connection: Any,
    name: str,
) -> sa.RowMapping | None:
    return cast(
        sa.RowMapping | None,
        connection.execute(
            text(
                """
                SELECT
                    index_metadata.indisvalid AS valid,
                    table_relation.relname AS table_name,
                    index_metadata.indisunique AS is_unique,
                    index_metadata.indpred IS NULL AS has_no_predicate,
                    index_metadata.indexprs IS NULL AS has_no_expressions,
                    access_method.amname AS access_method,
                    index_metadata.indnkeyatts AS key_count,
                    index_metadata.indnatts AS total_count,
                    array_agg(attribute.attname ORDER BY key.ordinality)
                        FILTER (
                            WHERE key.ordinality <= index_metadata.indnkeyatts
                        ) AS columns,
                    pg_get_indexdef(index_relation.oid) AS definition
                FROM pg_class AS index_relation
                JOIN pg_namespace AS namespace
                    ON namespace.oid = index_relation.relnamespace
                JOIN pg_index AS index_metadata
                    ON index_metadata.indexrelid = index_relation.oid
                JOIN pg_class AS table_relation
                    ON table_relation.oid = index_metadata.indrelid
                JOIN pg_am AS access_method
                    ON access_method.oid = index_relation.relam
                JOIN LATERAL unnest(index_metadata.indkey)
                    WITH ORDINALITY AS key(attnum, ordinality) ON TRUE
                LEFT JOIN pg_attribute AS attribute
                    ON attribute.attrelid = index_metadata.indrelid
                    AND attribute.attnum = key.attnum
                WHERE
                    namespace.nspname = current_schema()
                    AND index_relation.relname = :name
                GROUP BY
                    index_metadata.indisvalid,
                    table_relation.relname,
                    index_metadata.indisunique,
                    index_metadata.indpred IS NULL,
                    index_metadata.indexprs IS NULL,
                    access_method.amname,
                    index_metadata.indnkeyatts,
                    index_metadata.indnatts,
                    pg_get_indexdef(index_relation.oid)
                """
            ),
            {"name": name},
        )
        .mappings()
        .one_or_none(),
    )


def _is_exact_postgresql_work_load_index(
    row: sa.RowMapping,
    *,
    table: str,
    columns: tuple[str, ...],
) -> bool:
    expected_suffix = f"USING btree ({', '.join(columns)})"
    return bool(
        row["table_name"] == table
        and tuple(row["columns"] or ()) == columns
        and str(row["definition"]).endswith(expected_suffix)
        and not row["is_unique"]
        and row["has_no_predicate"]
        and row["has_no_expressions"]
        and row["access_method"] == "btree"
        and row["key_count"] == len(columns)
        and row["total_count"] == len(columns)
    )


def _ensure_canonical_chart_payloads(sync_conn: object) -> None:
    """Idempotently upgrade supported inline legacy chart payloads."""

    from cognis.rendering.rich_visuals import upgrade_legacy_chart_payload

    inspector = cast(Any, inspect(sync_conn))
    if "deliverables" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("deliverables")}
    if not {"deliverable_id", "rich_payload"}.issubset(columns):
        return

    metadata = sa.MetaData()
    deliverables = sa.Table("deliverables", metadata, autoload_with=cast(Any, sync_conn))
    cursor: str | None = None
    while True:
        query = (
            sa.select(deliverables.c.deliverable_id, deliverables.c.rich_payload)
            .where(deliverables.c.rich_payload.is_not(None))
            .order_by(deliverables.c.deliverable_id)
            .limit(100)
        )
        if cursor is not None:
            query = query.where(deliverables.c.deliverable_id > cursor)
        rows = list(sync_conn.execute(query))  # type: ignore[attr-defined]
        if not rows:
            return
        for deliverable_id, payload in rows:
            cursor = str(deliverable_id)
            if not isinstance(payload, dict):
                continue
            result = upgrade_legacy_chart_payload(payload)
            if result.upgraded_blocks:
                sync_conn.execute(  # type: ignore[attr-defined]
                    deliverables.update()
                    .where(deliverables.c.deliverable_id == deliverable_id)
                    .values(rich_payload=result.payload)
                )


def _ensure_channel_delivery_progress_columns(sync_conn: object) -> None:
    """Apply additive channel outbox migrations during normal bootstrap."""

    inspector = cast(Any, inspect(sync_conn))
    if "channel_delivery_outbox" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("channel_delivery_outbox")}
    execute = sync_conn.execute  # type: ignore[attr-defined]
    if "completed_chunk_count" not in columns:
        execute(
            text(
                "ALTER TABLE channel_delivery_outbox "
                "ADD COLUMN completed_chunk_count INTEGER NOT NULL DEFAULT 0"
            )
        )
    if "projected_chunk_count" not in columns:
        execute(
            text("ALTER TABLE channel_delivery_outbox ADD COLUMN projected_chunk_count INTEGER")
        )
    if "projection_digest" not in columns:
        execute(text("ALTER TABLE channel_delivery_outbox ADD COLUMN projection_digest VARCHAR"))
    if "inflight_chunk_index" not in columns:
        execute(text("ALTER TABLE channel_delivery_outbox ADD COLUMN inflight_chunk_index INTEGER"))
    if "inflight_idempotent" not in columns:
        execute(text("ALTER TABLE channel_delivery_outbox ADD COLUMN inflight_idempotent BOOLEAN"))
    if "attachments_json" not in columns:
        execute(text("ALTER TABLE channel_delivery_outbox ADD COLUMN attachments_json JSON"))
    if "deliverable_id" not in columns:
        execute(text("ALTER TABLE channel_delivery_outbox ADD COLUMN deliverable_id VARCHAR"))
    if "reply_to_id" not in columns:
        execute(text("ALTER TABLE channel_delivery_outbox ADD COLUMN reply_to_id VARCHAR"))
    if "direct_turn_request_id" not in columns:
        execute(
            text("ALTER TABLE channel_delivery_outbox ADD COLUMN direct_turn_request_id VARCHAR")
        )
    if "direct_turn_fencing_token" not in columns:
        execute(
            text("ALTER TABLE channel_delivery_outbox ADD COLUMN direct_turn_fencing_token BIGINT")
        )


def _ensure_channel_delivery_route_release_columns(sync_conn: object) -> None:
    """Add durable route-release evidence without changing delivery outcome."""

    inspector = cast(Any, inspect(sync_conn))
    if "channel_delivery_outbox" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("channel_delivery_outbox")}
    execute = sync_conn.execute  # type: ignore[attr-defined]
    if "route_released_at" not in columns:
        timestamp_type = (
            "TIMESTAMP WITH TIME ZONE"
            if cast(Any, sync_conn).dialect.name == "postgresql"
            else "TIMESTAMP"
        )
        execute(
            text(
                f"ALTER TABLE channel_delivery_outbox ADD COLUMN route_released_at {timestamp_type}"
            )
        )
    if "route_release_audit" not in columns:
        execute(text("ALTER TABLE channel_delivery_outbox ADD COLUMN route_release_audit JSON"))


def _ensure_workflow_creation_origin(sync_conn: object) -> None:
    """Record trusted creation origin without granting legacy rows authority."""
    connection = cast(Any, sync_conn)
    inspector = inspect(connection)
    for table in ("tasks", "schedules"):
        if inspector.has_table(table) and "creation_origin" not in {
            column["name"] for column in inspector.get_columns(table)
        }:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN creation_origin VARCHAR"))


def _ensure_configuring_agent_columns(sync_conn: object) -> None:
    """Add the audit-only agent that last configured a task's or schedule's origin."""
    connection = cast(Any, sync_conn)
    inspector = inspect(connection)
    for table in ("tasks", "schedules"):
        if inspector.has_table(table) and "configured_by_agent_id" not in {
            column["name"] for column in inspector.get_columns(table)
        }:
            connection.execute(
                text(f"ALTER TABLE {table} ADD COLUMN configured_by_agent_id VARCHAR")
            )


def _ensure_task_creator_agent_column(sync_conn: object) -> None:
    """Add the optional task author-agent marker for delegated task control."""

    inspector = cast(Any, inspect(sync_conn))
    task_columns = {column["name"] for column in inspector.get_columns("tasks")}
    if "created_by_agent_id" not in task_columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE tasks ADD COLUMN created_by_agent_id VARCHAR")
        )


def _ensure_local_model_runtime_columns(sync_conn: object) -> None:
    """Add operation intent used by the managed Ollama runtime."""

    inspector = cast(Any, inspect(sync_conn))
    if "local_model_operations" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("local_model_operations")}
    if "post_pull_provider_upsert" not in columns:
        dialect_name = str(getattr(getattr(sync_conn, "dialect", None), "name", ""))
        boolean_default = "FALSE" if dialect_name == "postgresql" else "0"
        sync_conn.execute(  # type: ignore[attr-defined]
            text(
                "ALTER TABLE local_model_operations "
                f"ADD COLUMN post_pull_provider_upsert "
                f"BOOLEAN NOT NULL DEFAULT {boolean_default}"
            )
        )


def _ensure_local_model_byte_counter_types(sync_conn: object) -> None:
    """Widen legacy PostgreSQL local-model byte counters without rebuilding SQLite."""

    dialect_name = str(getattr(getattr(sync_conn, "dialect", None), "name", ""))
    if dialect_name != "postgresql":
        # SQLite INTEGER already stores signed 64-bit values. Rebuilding these related
        # tables during every bootstrap would be less safe than retaining its affinity.
        return
    inspector = cast(Any, inspect(sync_conn))
    tables = set(inspector.get_table_names())
    execute = sync_conn.execute  # type: ignore[attr-defined]
    for table_name, column_name in (
        ("local_model_operations", "progress_bytes"),
        ("local_model_target_statuses", "observed_size_bytes"),
    ):
        if table_name not in tables:
            continue
        column = next(
            (
                candidate
                for candidate in inspector.get_columns(table_name)
                if candidate["name"] == column_name
            ),
            None,
        )
        column_type = column["type"] if column is not None else None
        if isinstance(column_type, sa.BigInteger):
            continue
        if isinstance(column_type, sa.Integer):
            execute(text(f"ALTER TABLE {table_name} ALTER COLUMN {column_name} TYPE BIGINT"))


def _ensure_local_model_provider_columns(sync_conn: object) -> None:
    """Add the reusable managed-provider identity used by local models."""

    inspector = cast(Any, inspect(sync_conn))
    if "llm_providers" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("llm_providers")}
    if "managed_local_key" not in columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE llm_providers ADD COLUMN managed_local_key VARCHAR")
        )
    indexes = {index["name"] for index in inspector.get_indexes("llm_providers")}
    if "uq_llm_providers_managed_local_key" not in indexes:
        sync_conn.execute(  # type: ignore[attr-defined]
            text(
                "CREATE UNIQUE INDEX uq_llm_providers_managed_local_key "
                "ON llm_providers (managed_local_key)"
            )
        )


def _ensure_task_session_policy_column(sync_conn: object) -> None:
    """Add optional task session policy storage."""

    inspector = cast(Any, inspect(sync_conn))
    task_columns = {column["name"] for column in inspector.get_columns("tasks")}
    if "session_policy" not in task_columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE tasks ADD COLUMN session_policy JSON")
        )


def _ensure_task_control_conversation_column(sync_conn: object) -> None:
    """Add the durable one-to-one task control-conversation link."""

    inspector = cast(Any, inspect(sync_conn))
    task_columns = {column["name"] for column in inspector.get_columns("tasks")}
    if "control_conversation_id" not in task_columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE tasks ADD COLUMN control_conversation_id VARCHAR")
        )
    if "control_conversation_claimed_at" not in task_columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE tasks ADD COLUMN control_conversation_claimed_at TIMESTAMP")
        )
    indexes = {index["name"] for index in inspector.get_indexes("tasks")}
    if "ux_tasks_control_conversation_id" not in indexes:
        sync_conn.execute(  # type: ignore[attr-defined]
            text(
                "CREATE UNIQUE INDEX ux_tasks_control_conversation_id "
                "ON tasks (control_conversation_id)"
            )
        )


def _ensure_knowledgebase_schema(sync_conn: object) -> None:
    """Create optional knowledgebase tables and additive artifact columns."""

    from cognis.store.models import (
        KnowledgebaseArtifactRow,
        KnowledgebaseChunkRow,
        KnowledgebaseGrantRow,
        KnowledgebaseIndexJobRow,
        KnowledgebaseRow,
    )

    _create_model_table(KnowledgebaseRow, sync_conn)
    _create_model_table(KnowledgebaseGrantRow, sync_conn)
    for index in _model_table(KnowledgebaseGrantRow).indexes:
        index.create(bind=_as_connection(sync_conn), checkfirst=True)
    _create_model_table(KnowledgebaseArtifactRow, sync_conn)
    _create_model_table(KnowledgebaseChunkRow, sync_conn)
    _create_model_table(KnowledgebaseIndexJobRow, sync_conn)

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    attachment_columns = {
        column["name"] for column in inspector.get_columns("knowledgebase_artifacts")
    }
    for column_name, ddl in (
        ("source_path", "VARCHAR"),
        ("pending_artifact_id", "VARCHAR"),
        ("pending_source_hash", "VARCHAR"),
        ("active_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("desired_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("active_metadata", "JSON"),
    ):
        if column_name not in attachment_columns:
            execute(text(f"ALTER TABLE knowledgebase_artifacts ADD COLUMN {column_name} {ddl}"))
    execute(
        text(
            "UPDATE knowledgebase_artifacts SET active_metadata = metadata "
            "WHERE active_generation > 0 AND active_metadata IS NULL"
        )
    )
    chunk_columns = {column["name"] for column in inspector.get_columns("knowledgebase_chunks")}
    if "generation" not in chunk_columns:
        execute(
            text(
                "ALTER TABLE knowledgebase_chunks ADD COLUMN generation INTEGER NOT NULL DEFAULT 0"
            )
        )
    job_columns = {column["name"] for column in inspector.get_columns("knowledgebase_index_jobs")}
    added_job_generation = "generation" not in job_columns
    if "generation" not in job_columns:
        execute(
            text(
                "ALTER TABLE knowledgebase_index_jobs "
                "ADD COLUMN generation INTEGER NOT NULL DEFAULT 0"
            )
        )
    if added_job_generation:
        execute(
            text(
                "UPDATE knowledgebase_index_jobs "
                "SET status = 'cancelled', error = 'cancelled_by_generation_schema_upgrade', "
                "completed_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP "
                "WHERE status IN ('queued', 'running')"
            )
        )

    execute(
        text(
            "UPDATE knowledgebase_artifacts SET active_generation = 1 "
            "WHERE active_generation = 0 AND (chunk_count > 0 OR EXISTS ("
            "SELECT 1 FROM knowledgebase_chunks "
            "WHERE knowledgebase_chunks.kb_artifact_id = "
            "knowledgebase_artifacts.kb_artifact_id))"
        )
    )
    execute(
        text(
            "UPDATE knowledgebase_artifacts SET active_metadata = metadata "
            "WHERE active_generation > 0 AND active_metadata IS NULL"
        )
    )
    execute(
        text(
            "UPDATE knowledgebase_artifacts "
            "SET desired_generation = active_generation "
            "WHERE desired_generation < active_generation"
        )
    )
    execute(
        text(
            "UPDATE knowledgebase_chunks SET generation = 1 "
            "WHERE generation = 0 AND EXISTS ("
            "SELECT 1 FROM knowledgebase_artifacts "
            "WHERE knowledgebase_artifacts.kb_artifact_id = "
            "knowledgebase_chunks.kb_artifact_id "
            "AND knowledgebase_artifacts.active_generation = 1)"
        )
    )

    attachment_indexes = {
        index["name"] for index in inspector.get_indexes("knowledgebase_artifacts")
    }
    if "ix_kb_artifacts_pending_artifact" not in attachment_indexes:
        execute(
            text(
                "CREATE INDEX ix_kb_artifacts_pending_artifact "
                "ON knowledgebase_artifacts (pending_artifact_id)"
            )
        )
    if "uq_kb_artifacts_live_source_path" not in attachment_indexes:
        execute(
            text(
                "CREATE UNIQUE INDEX uq_kb_artifacts_live_source_path "
                "ON knowledgebase_artifacts (knowledgebase_id, source_path) "
                "WHERE source_path IS NOT NULL "
                "AND status NOT IN ('detached', 'removed')"
            )
        )
    chunk_indexes = {index["name"] for index in inspector.get_indexes("knowledgebase_chunks")}
    if "ix_kb_chunks_attachment_index" in chunk_indexes:
        execute(text("DROP INDEX ix_kb_chunks_attachment_index"))
    if "ix_kb_chunks_attachment_generation_index" not in chunk_indexes:
        execute(
            text(
                "CREATE INDEX ix_kb_chunks_attachment_generation_index "
                "ON knowledgebase_chunks (kb_artifact_id, generation, chunk_index)"
            )
        )
    job_indexes = {index["name"] for index in inspector.get_indexes("knowledgebase_index_jobs")}
    if "uq_kb_jobs_live_attachment_generation_type" not in job_indexes:
        execute(
            text(
                "CREATE UNIQUE INDEX uq_kb_jobs_live_attachment_generation_type "
                "ON knowledgebase_index_jobs (kb_artifact_id, generation, job_type) "
                "WHERE status IN ('queued', 'running')"
            )
        )

    artifact_columns = {column["name"] for column in inspector.get_columns("artifacts")}
    if "content_hash" not in artifact_columns:
        execute(text("ALTER TABLE artifacts ADD COLUMN content_hash VARCHAR"))
    if "source_tool_call_id" not in artifact_columns:
        execute(text("ALTER TABLE artifacts ADD COLUMN source_tool_call_id VARCHAR"))
    if "source_anchor" not in artifact_columns:
        execute(text("ALTER TABLE artifacts ADD COLUMN source_anchor VARCHAR"))
    if "updated_at" not in artifact_columns:
        execute(
            text(
                "ALTER TABLE artifacts ADD COLUMN updated_at TIMESTAMP WITH TIME ZONE "
                "DEFAULT CURRENT_TIMESTAMP"
            )
        )

    # Keep production startup equivalent to Alembic revision 094.  Every
    # mutation is NULL-only or guarded so repeated startup remains deterministic
    # and old controller versions can safely ignore the additive schema.
    artifacts = sa.Table("artifacts", sa.MetaData(), autoload_with=cast(Any, sync_conn))
    execute(
        artifacts.update()
        .where(
            artifacts.c.purpose == "tool_artifact",
            artifacts.c.source_tool_call_id.is_(None),
            artifacts.c.conversation_id.is_not(None),
        )
        .values(source_tool_call_id=artifacts.c.conversation_id)
    )
    execute(
        artifacts.update()
        .where(
            artifacts.c.purpose == "tool_artifact",
            artifacts.c.source_anchor.is_(None),
            artifacts.c.session_id.is_not(None),
        )
        .values(source_anchor=artifacts.c.session_id)
    )
    legacy_tool_outputs = execute(
        sa.select(artifacts.c.artifact_id, artifacts.c.filename).where(
            artifacts.c.purpose == "tool_output",
            artifacts.c.source_tool_call_id.is_(None),
            artifacts.c.filename.is_not(None),
        )
    ).all()
    for artifact_id, filename in legacy_tool_outputs:
        filename_text = str(filename or "")
        if not filename_text.endswith(".txt"):
            continue
        source_tool_call_id = filename_text[:-4].strip()
        if not source_tool_call_id:
            continue
        execute(
            artifacts.update()
            .where(
                artifacts.c.artifact_id == artifact_id,
                artifacts.c.source_tool_call_id.is_(None),
            )
            .values(source_tool_call_id=source_tool_call_id)
        )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_artifacts_tool_source "
            "ON artifacts (owner_email, source_tool_call_id, source_anchor)"
        )
    )


def _ensure_session_lifecycle_columns(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    session_columns = {column["name"] for column in inspector.get_columns("sessions")}
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "idle_since" not in session_columns:
        execute(text("ALTER TABLE sessions ADD COLUMN idle_since TIMESTAMP WITH TIME ZONE"))
    if "updated_at" not in session_columns:
        execute(
            text(
                "ALTER TABLE sessions ADD COLUMN updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"
            )
        )
        execute(text("UPDATE sessions SET updated_at = COALESCE(updated_at, started_at)"))


def _ensure_delegate_lineage_column(sync_conn: object) -> None:
    """Add explicit lightweight delegate lineage metadata."""

    inspector = cast(Any, inspect(sync_conn))
    session_columns = {column["name"] for column in inspector.get_columns("sessions")}
    if "delegation_metadata" not in session_columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE sessions ADD COLUMN delegation_metadata JSON")
        )
        sync_conn.execute(  # type: ignore[attr-defined]
            text("UPDATE sessions SET delegation_metadata = '{}' WHERE delegation_metadata IS NULL")
        )


def _ensure_todos_tables(sync_conn: object) -> None:
    """Create first-class TODO state tables."""

    from cognis.store.models import ConversationTodo, SessionTodo

    _create_model_table(ConversationTodo, sync_conn)
    _create_model_table(SessionTodo, sync_conn)
    sync_conn.execute(  # type: ignore[attr-defined]
        text(
            """
            INSERT INTO conversation_todos (
                conversation_id,
                position,
                content,
                status,
                priority,
                created_at,
                updated_at
            )
            SELECT
                selected.conversation_id,
                st.position,
                st.content,
                st.status,
                st.priority,
                st.created_at,
                st.updated_at
            FROM (
                SELECT
                    s.conversation_id AS conversation_id,
                    s.session_id AS session_id,
                    ROW_NUMBER() OVER (
                        PARTITION BY s.conversation_id
                        ORDER BY
                            CASE WHEN c.active_session_id = s.session_id THEN 0 ELSE 1 END,
                            s.updated_at DESC,
                            s.started_at DESC
                    ) AS rn
                FROM sessions s
                JOIN conversations c ON c.conversation_id = s.conversation_id
                WHERE (
                    c.active_session_id = s.session_id
                    OR (c.active_session_id IS NULL AND s.status IN ('active', 'idle'))
                )
            ) selected
            JOIN session_todos st ON st.session_id = selected.session_id
            WHERE selected.rn = 1
              AND NOT EXISTS (
                  SELECT 1
                  FROM conversation_todos existing
                  WHERE existing.conversation_id = selected.conversation_id
              )
            """
        )
    )


def _ensure_conversation_lineage_columns(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    if not inspector.has_table("conversations"):
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]
    columns = {column["name"] for column in inspector.get_columns("conversations")}
    names = (
        "lineage_kind",
        "fork_source_conversation_id",
        "fork_source_session_id",
        "lineage_task_id",
        "lineage_step_run_id",
    )
    for name in names:
        if name not in columns:
            execute(text(f"ALTER TABLE conversations ADD COLUMN {name} VARCHAR"))
    session_columns = {column["name"] for column in inspector.get_columns("sessions")}
    if "source_session_id" not in session_columns:
        execute(text("ALTER TABLE sessions ADD COLUMN source_session_id VARCHAR"))
    indexes = (
        (
            "ix_conversations_owner_fork_conversation",
            "user_email, fork_source_conversation_id, conversation_id",
        ),
        (
            "ix_conversations_owner_fork_session",
            "user_email, fork_source_session_id, conversation_id",
        ),
        ("ix_conversations_owner_lineage_task", "user_email, lineage_task_id, conversation_id"),
        ("ix_conversations_owner_lineage_step", "user_email, lineage_step_run_id, conversation_id"),
    )
    for name, fields in indexes:
        execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON conversations ({fields})"))
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_sessions_owner_source_session "
            "ON sessions (user_email, source_session_id)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_sessions_owner_parent_session "
            "ON sessions (user_email, parent_session_id, session_id)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_sessions_owner_previous_session "
            "ON sessions (user_email, previous_session_id, session_id)"
        )
    )
    if inspector.has_table("tasks"):
        execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_tasks_owner_source_ref "
                "ON tasks (created_by, source_ref, task_id)"
            )
        )


def _ensure_session_compaction_columns(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    session_columns = {column["name"] for column in inspector.get_columns("sessions")}
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "previous_session_id" not in session_columns:
        execute(text("ALTER TABLE sessions ADD COLUMN previous_session_id VARCHAR"))
    if "completion_reason" not in session_columns:
        execute(text("ALTER TABLE sessions ADD COLUMN completion_reason VARCHAR"))
    if "result_content" not in session_columns:
        execute(text("ALTER TABLE sessions ADD COLUMN result_content TEXT"))


def _ensure_session_activity_scope_column(sync_conn: object) -> None:
    """Add and deterministically backfill activity scopes for bootstrap upgrades."""

    inspector = cast(Any, inspect(sync_conn))
    columns = {column["name"] for column in inspector.get_columns("sessions")}
    execute = sync_conn.execute  # type: ignore[attr-defined]
    if "activity_scope_id" not in columns:
        execute(text("ALTER TABLE sessions ADD COLUMN activity_scope_id VARCHAR"))

    rows = execute(
        text(
            """
            SELECT session_id, parent_session_id, previous_session_id, completion_reason
            FROM sessions
            ORDER BY started_at, session_id
            """
        )
    ).mappings()
    by_id = {str(row["session_id"]): dict(row) for row in rows}
    scopes: dict[str, str] = {}
    unresolved = set(by_id)
    while unresolved:
        progressed = False
        for session_id in sorted(unresolved):
            row = by_id[session_id]
            parent_id = row["parent_session_id"]
            previous_id = row["previous_session_id"]
            if parent_id:
                if parent_id in by_id and parent_id not in scopes:
                    continue
                scopes[session_id] = scopes.get(parent_id, session_id)
            elif previous_id:
                if previous_id in by_id and previous_id not in scopes:
                    continue
                predecessor = by_id.get(previous_id)
                scopes[session_id] = (
                    session_id
                    if predecessor and predecessor["completion_reason"] == "user_reset"
                    else scopes.get(previous_id, session_id)
                )
            else:
                scopes[session_id] = session_id
            unresolved.remove(session_id)
            progressed = True
        if not progressed:
            for session_id in unresolved:
                scopes[session_id] = session_id
            break
    for session_id, activity_scope_id in scopes.items():
        execute(
            text(
                "UPDATE sessions SET activity_scope_id = :activity_scope_id "
                "WHERE session_id = :session_id AND activity_scope_id IS NULL"
            ),
            {"session_id": session_id, "activity_scope_id": activity_scope_id},
        )
    dialect = inspector.bind.dialect.name
    refreshed = {
        column["name"]: column for column in cast(Any, inspect(sync_conn)).get_columns("sessions")
    }
    if refreshed["activity_scope_id"].get("nullable", True):
        if dialect == "postgresql":
            execute(text("ALTER TABLE sessions ALTER COLUMN activity_scope_id SET NOT NULL"))
        elif dialect == "sqlite":
            execute(
                text(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_sessions_activity_scope_not_null_insert
                    BEFORE INSERT ON sessions
                    WHEN NEW.activity_scope_id IS NULL
                    BEGIN
                        SELECT RAISE(ABORT, 'sessions.activity_scope_id must not be null');
                    END
                    """
                )
            )
            execute(
                text(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_sessions_activity_scope_not_null_update
                    BEFORE UPDATE OF activity_scope_id ON sessions
                    WHEN NEW.activity_scope_id IS NULL
                    BEGIN
                        SELECT RAISE(ABORT, 'sessions.activity_scope_id must not be null');
                    END
                    """
                )
            )
        else:
            execute(text("ALTER TABLE sessions ALTER COLUMN activity_scope_id SET NOT NULL"))


def _ensure_task_source_session_column(sync_conn: object) -> None:
    """Add task origin-session provenance for bootstrap upgrades."""

    inspector = cast(Any, inspect(sync_conn))
    columns = {column["name"] for column in inspector.get_columns("tasks")}
    execute = sync_conn.execute  # type: ignore[attr-defined]
    if "source_session_id" not in columns:
        execute(text("ALTER TABLE tasks ADD COLUMN source_session_id VARCHAR"))
    execute(
        text(
            """
            UPDATE tasks
            SET source_session_id = (
                SELECT sessions.session_id
                FROM sessions
                WHERE sessions.conversation_id = tasks.source_ref
                  AND sessions.started_at <= tasks.created_at
                  AND (
                      sessions.completed_at IS NULL
                      OR sessions.completed_at >= tasks.created_at
                  )
            )
            WHERE source_session_id IS NULL
              AND source_type IN ('chat', 'agent')
              AND (
                  SELECT COUNT(*)
                  FROM sessions
                  WHERE sessions.conversation_id = tasks.source_ref
                    AND sessions.started_at <= tasks.created_at
                    AND (
                        sessions.completed_at IS NULL
                        OR sessions.completed_at >= tasks.created_at
                    )
              ) = 1
            """
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_tasks_owner_source_session "
            "ON tasks (created_by, source_session_id, task_id)"
        )
    )


def _ensure_api_key_columns(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    api_key_columns = {column["name"] for column in inspector.get_columns("api_keys")}
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "last_used_at" not in api_key_columns:
        execute(text("ALTER TABLE api_keys ADD COLUMN last_used_at TIMESTAMP WITH TIME ZONE"))


def _ensure_harness_recovery_tables(sync_conn: object) -> None:
    """Create durable recovery tables introduced after the MVP bootstrap."""

    from cognis.store.models import FollowUpDedupeRow, FollowUpIntentRow, RememberQueueRow

    _create_model_table(RememberQueueRow, sync_conn)
    _create_model_table(FollowUpDedupeRow, sync_conn)
    _create_model_table(FollowUpIntentRow, sync_conn)

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    for table_name in ("follow_up_intents", "follow_up_dedupe"):
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        if "lease_owner" not in columns:
            execute(text(f"ALTER TABLE {table_name} ADD COLUMN lease_owner VARCHAR"))
        if "lease_expires_at" not in columns:
            execute(
                text(
                    f"ALTER TABLE {table_name} ADD COLUMN lease_expires_at TIMESTAMP WITH TIME ZONE"
                )
            )

    inspector = cast(Any, inspect(sync_conn))
    intent_indexes = {index["name"] for index in inspector.get_indexes("follow_up_intents")}
    if "ix_follow_up_intents_lease" not in intent_indexes:
        execute(
            text(
                "CREATE INDEX ix_follow_up_intents_lease "
                "ON follow_up_intents (status, lease_expires_at)"
            )
        )
    dedupe_indexes = {index["name"] for index in inspector.get_indexes("follow_up_dedupe")}
    if "ix_follow_up_dedupe_lease" not in dedupe_indexes:
        execute(
            text(
                "CREATE INDEX ix_follow_up_dedupe_lease "
                "ON follow_up_dedupe (status, lease_expires_at)"
            )
        )


def _ensure_tool_classification_table(sync_conn: object) -> None:
    """Create the durable tool classification table."""

    from cognis.store.models import ToolClassificationRow

    _create_model_table(ToolClassificationRow, sync_conn)


def _ensure_tool_classification_override_table(sync_conn: object) -> None:
    """Create the durable tool classification override table."""

    from cognis.store.models import ToolClassificationOverrideRow

    _create_model_table(ToolClassificationOverrideRow, sync_conn)


def _ensure_browser_sessions_table(sync_conn: object) -> None:
    """Create the durable browser session table."""

    from cognis.store.models import BrowserSession

    _create_model_table(BrowserSession, sync_conn)


def _ensure_native_sessions_table(sync_conn: object) -> None:
    """Create the durable native refresh session table."""

    from cognis.store.models import NativeSession

    _create_model_table(NativeSession, sync_conn)


def _ensure_mfa_tables(sync_conn: object) -> None:
    """Create focused TOTP MFA persistence tables."""

    from cognis.store.models import (
        MfaAttemptBudget,
        MfaChallenge,
        MfaRecoveryCode,
        UserTotpFactor,
    )

    _create_model_table(UserTotpFactor, sync_conn)
    _create_model_table(MfaRecoveryCode, sync_conn)
    _create_model_table(MfaChallenge, sync_conn)
    _create_model_table(MfaAttemptBudget, sync_conn)


def _ensure_user_auth_version(sync_conn: object) -> None:
    """Add the durable access-token revocation version to existing users."""

    inspector = cast(Any, inspect(sync_conn))
    columns = {column["name"] for column in inspector.get_columns("users")}
    if "auth_version" not in columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 0")
        )


def _ensure_session_auth_versions(sync_conn: object) -> None:
    """Add auth-version bindings to pre-existing sessions and MFA challenges."""

    inspector = cast(Any, inspect(sync_conn))
    for table_name in ("browser_sessions", "native_sessions", "mfa_challenges"):
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        if "auth_version" not in columns:
            sync_conn.execute(  # type: ignore[attr-defined]
                text(f"ALTER TABLE {table_name} ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 0")
            )


def _ensure_push_subscriptions_table(sync_conn: object) -> None:
    """Create the browser Web Push subscriptions table."""

    from cognis.store.models import PushSubscriptionRow

    _create_model_table(PushSubscriptionRow, sync_conn)


def _ensure_channel_preferred_delivery_column(sync_conn: object) -> None:
    """Add preferred task delivery marker to existing channel accounts."""

    inspector = cast(Any, inspect(sync_conn))
    channel_columns = {column["name"] for column in inspector.get_columns("channel_accounts")}
    if "preferred_for_task_delivery" not in channel_columns:
        dialect_name = cast(Any, sync_conn).dialect.name
        default = "FALSE" if dialect_name == "postgresql" else "0"
        sync_conn.execute(  # type: ignore[attr-defined]
            text(
                "ALTER TABLE channel_accounts "
                f"ADD COLUMN preferred_for_task_delivery BOOLEAN NOT NULL DEFAULT {default}"
            )
        )


def _ensure_projects_tables(sync_conn: object) -> None:
    """Create durable project and project source tables."""

    from cognis.store.models import ProjectRow, ProjectSourceRow

    _create_model_table(ProjectRow, sync_conn)
    _create_model_table(ProjectSourceRow, sync_conn)


def _ensure_project_links_workflows_grants(sync_conn: object) -> None:
    """Create project link/grant tables and nullable project link columns."""

    from cognis.store.models import ProjectGrantRow, ProjectWorkflowRow

    _create_model_table(ProjectWorkflowRow, sync_conn)
    _create_model_table(ProjectGrantRow, sync_conn)
    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    task_columns = {column["name"] for column in inspector.get_columns("tasks")}
    schedule_columns = {column["name"] for column in inspector.get_columns("schedules")}
    conversation_columns = {column["name"] for column in inspector.get_columns("conversations")}
    if "project_id" not in task_columns:
        execute(text("ALTER TABLE tasks ADD COLUMN project_id VARCHAR"))
    if "attempt_number" not in task_columns:
        execute(text("ALTER TABLE tasks ADD COLUMN attempt_number INTEGER NOT NULL DEFAULT 1"))
    if "project_id" not in schedule_columns:
        execute(text("ALTER TABLE schedules ADD COLUMN project_id VARCHAR"))
    if "project_id" not in conversation_columns:
        execute(text("ALTER TABLE conversations ADD COLUMN project_id VARCHAR"))
    execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_project_id ON tasks (project_id)"))
    execute(text("CREATE INDEX IF NOT EXISTS ix_schedules_project_id ON schedules (project_id)"))
    execute(
        text("CREATE INDEX IF NOT EXISTS ix_conversations_project_id ON conversations (project_id)")
    )


def _ensure_project_collaboration_schema(sync_conn: object) -> None:
    """Create project agents, resource visibility columns, and project roles."""

    from cognis.store.models import ProjectAgentRow

    _create_model_table(ProjectAgentRow, sync_conn)
    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    for table in ("conversations", "tasks"):
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "visibility" not in columns:
            # Existing rows predate project sharing and stay author-only.
            execute(
                text(
                    f"ALTER TABLE {table} ADD COLUMN visibility VARCHAR NOT NULL DEFAULT 'private'"
                )
            )
    execute(text("UPDATE project_grants SET permission = 'member' WHERE permission = 'use'"))


def _ensure_task_board_indexes(sync_conn: object) -> None:
    """Create indexes used by paginated task list and kanban board queries."""

    execute = sync_conn.execute  # type: ignore[attr-defined]
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_tasks_owner_updated "
            "ON tasks (created_by, updated_at, task_id)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_tasks_owner_status_updated "
            "ON tasks (created_by, status, updated_at, task_id)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_tasks_owner_agent_updated "
            "ON tasks (created_by, agent_id, updated_at, task_id)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_tasks_owner_project_updated "
            "ON tasks (created_by, project_id, updated_at, task_id)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_tasks_owner_workflow_updated "
            "ON tasks (created_by, workflow_id, updated_at, task_id)"
        )
    )


def _ensure_step_history_columns(sync_conn: object) -> None:
    """Add revision-history columns needed by later Stage 33 phases."""

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    step_columns = {column["name"] for column in inspector.get_columns("step_runs")}
    deliverable_columns = {column["name"] for column in inspector.get_columns("deliverables")}
    if "attempt_number" not in step_columns:
        execute(text("ALTER TABLE step_runs ADD COLUMN attempt_number INTEGER NOT NULL DEFAULT 1"))
    if "superseded_by_step_run_id" not in step_columns:
        execute(text("ALTER TABLE step_runs ADD COLUMN superseded_by_step_run_id VARCHAR"))
    if "attempt_number" not in deliverable_columns:
        execute(
            text("ALTER TABLE deliverables ADD COLUMN attempt_number INTEGER NOT NULL DEFAULT 1")
        )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_step_runs_superseded_by "
            "ON step_runs (superseded_by_step_run_id)"
        )
    )


def _ensure_task_comments_table(sync_conn: object) -> None:
    """Create durable task comments table."""

    from cognis.store.models import TaskCommentRow

    _create_model_table(TaskCommentRow, sync_conn)


def _ensure_tts_cache_table(sync_conn: object) -> None:
    """Create the TTS audio cache metadata table."""

    from cognis.store.models import TtsCacheRow

    _create_model_table(TtsCacheRow, sync_conn)


def _ensure_agent_grants_table(sync_conn: object) -> None:
    """Create the durable agent grants table."""

    from cognis.store.models import AgentGrantRow

    _create_model_table(AgentGrantRow, sync_conn)


def _ensure_agent_grant_overrides_column(sync_conn: object) -> None:
    """Add per-grantee override storage to existing agent grant tables."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("agent_grants")}
    except Exception:
        return
    if "grantee_overrides" not in columns:
        sync_conn.execute(text("ALTER TABLE agent_grants ADD COLUMN grantee_overrides JSON"))  # type: ignore[attr-defined]


def _ensure_agent_capabilities_column(sync_conn: object) -> None:
    """Add capabilities JSON column to agents table (idempotent)."""
    inspector = cast(Any, inspect(sync_conn))
    agent_columns = {column["name"] for column in inspector.get_columns("agents")}
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "capabilities" not in agent_columns:
        execute(text("ALTER TABLE agents ADD COLUMN capabilities JSON"))


def _ensure_agent_sync_metadata_column(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    agent_columns = {column["name"] for column in inspector.get_columns("agents")}
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "sync_metadata" not in agent_columns:
        execute(text("ALTER TABLE agents ADD COLUMN sync_metadata JSON DEFAULT '{}'"))


def _ensure_provider_is_default_column(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        provider_columns = {column["name"] for column in inspector.get_columns("llm_providers")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "is_default" not in provider_columns:
        execute(text("ALTER TABLE llm_providers ADD COLUMN is_default BOOLEAN NOT NULL DEFAULT 0"))


def _ensure_llm_provider_owner_schema(sync_conn: object) -> None:
    """Add owner-scoped LLM provider/routing columns for existing databases."""

    from cognis.store.models import LLMProviderAuthSession

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    dialect = sync_conn.dialect.name  # type: ignore[attr-defined]
    system_owner = SYSTEM_USER_EMAIL.replace("'", "''")

    try:
        provider_columns = {column["name"] for column in inspector.get_columns("llm_providers")}
    except Exception:
        provider_columns = set()
    if provider_columns and "owner_email" not in provider_columns:
        execute(
            text(
                "ALTER TABLE llm_providers "
                f"ADD COLUMN owner_email VARCHAR NOT NULL DEFAULT '{system_owner}'"
            )
        )

    try:
        routing_columns = {column["name"] for column in inspector.get_columns("model_routing")}
    except Exception:
        routing_columns = set()
    if routing_columns:
        if "route_id" not in routing_columns:
            execute(text("ALTER TABLE model_routing ADD COLUMN route_id VARCHAR"))
            execute(
                text(
                    "UPDATE model_routing SET route_id = 'route_' || task_type "
                    "WHERE route_id IS NULL"
                )
            )
            routing_columns.add("route_id")
        if "owner_email" not in routing_columns:
            execute(
                text(
                    "ALTER TABLE model_routing "
                    f"ADD COLUMN owner_email VARCHAR NOT NULL DEFAULT '{system_owner}'"
                )
            )
            routing_columns.add("owner_email")
        if dialect == "postgresql":
            execute(
                text(
                    "UPDATE model_routing SET route_id = 'route_' || task_type "
                    "WHERE route_id IS NULL"
                )
            )
            execute(text("ALTER TABLE model_routing ALTER COLUMN route_id SET NOT NULL"))
            pk = inspector.get_pk_constraint("model_routing")
            if pk.get("constrained_columns") != ["route_id"]:
                preparer = sync_conn.dialect.identifier_preparer  # type: ignore[attr-defined]
                pk_name = pk.get("name")
                if pk_name:
                    execute(
                        text(
                            "ALTER TABLE model_routing DROP CONSTRAINT "
                            f"{preparer.quote(str(pk_name))}"
                        )
                    )
                execute(text("ALTER TABLE model_routing ADD PRIMARY KEY (route_id)"))
            execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_model_routing_owner_task "
                    "ON model_routing (owner_email, task_type)"
                )
            )

    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_llm_providers_owner_email ON llm_providers (owner_email)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_llm_providers_owner_provider "
            "ON llm_providers (owner_email, provider_id)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_llm_providers_owner_default "
            "ON llm_providers (owner_email, is_default)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_model_routing_owner_email ON model_routing (owner_email)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_model_routing_owner_task "
            "ON model_routing (owner_email, task_type)"
        )
    )
    _create_model_table(LLMProviderAuthSession, sync_conn)


def _ensure_active_session_id_column(sync_conn: object) -> None:
    """Rename root_session_id → active_session_id on conversations table."""
    inspector = cast(Any, inspect(sync_conn))
    try:
        conv_columns = {column["name"] for column in inspector.get_columns("conversations")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "root_session_id" in conv_columns and "active_session_id" not in conv_columns:
        execute(
            text("ALTER TABLE conversations RENAME COLUMN root_session_id TO active_session_id")
        )
    elif "active_session_id" not in conv_columns:
        execute(text("ALTER TABLE conversations ADD COLUMN active_session_id VARCHAR"))


def _ensure_task_expected_output_column(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        task_columns = {column["name"] for column in inspector.get_columns("tasks")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "expected_output" not in task_columns:
        execute(text("ALTER TABLE tasks ADD COLUMN expected_output TEXT"))


def _ensure_conversation_title_source_column(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        conversation_columns = {column["name"] for column in inspector.get_columns("conversations")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "title_source" not in conversation_columns:
        execute(
            text(
                "ALTER TABLE conversations ADD COLUMN title_source VARCHAR NOT NULL DEFAULT 'unset'"
            )
        )
        execute(
            text(
                "UPDATE conversations SET title_source = CASE "
                "WHEN title IS NULL OR TRIM(title) = '' THEN 'unset' "
                "ELSE 'manual' END"
            )
        )


def _ensure_conversation_title_retry_column(sync_conn: object) -> None:
    """Add content-free title retry metadata without changing existing titles."""
    inspector = cast(Any, inspect(sync_conn))
    if "conversations" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("conversations")}
    if "title_generation_retry_at" not in columns:
        column_type = sa.TIMESTAMP(timezone=True).compile(
            dialect=cast(Connection, sync_conn).dialect
        )
        sync_conn.execute(  # type: ignore[attr-defined]
            text(f"ALTER TABLE conversations ADD COLUMN title_generation_retry_at {column_type}")
        )


def _ensure_conversation_starred_at_column(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        conversation_columns = {column["name"] for column in inspector.get_columns("conversations")}
    except Exception:
        return
    if "starred_at" not in conversation_columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE conversations ADD COLUMN starred_at TIMESTAMP WITH TIME ZONE")
        )


def _ensure_conversation_sidebar_activity_index(sync_conn: object) -> None:
    """Backfill and index conversation activity for sidebar list queries."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("conversations")}
    except Exception:
        return
    if "last_message_at" not in columns or "created_at" not in columns:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]
    execute(
        text("UPDATE conversations SET last_message_at = created_at WHERE last_message_at IS NULL")
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_conversations_owner_activity "
            "ON conversations (user_email, status, last_message_at, created_at)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_conversations_owner_agent_context "
            "ON conversations (user_email, status, agent_id, context_type)"
        )
    )


def _ensure_step_run_conversation_id_column(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("step_runs")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "conversation_id" not in columns:
        execute(text("ALTER TABLE step_runs ADD COLUMN conversation_id VARCHAR"))


def _ensure_agent_type_columns(sync_conn: object) -> None:
    """Add agent_type, is_system, hidden columns to agents table."""
    inspector = cast(Any, inspect(sync_conn))
    try:
        agent_columns = {column["name"] for column in inspector.get_columns("agents")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]
    false_literal = "FALSE" if inspector.bind.dialect.name == "postgresql" else "0"

    if "agent_type" not in agent_columns:
        execute(
            text("ALTER TABLE agents ADD COLUMN agent_type VARCHAR(20) NOT NULL DEFAULT 'primary'")
        )
    if "is_system" not in agent_columns:
        execute(
            text(
                f"ALTER TABLE agents ADD COLUMN is_system BOOLEAN NOT NULL DEFAULT {false_literal}"
            )
        )
    if "hidden" not in agent_columns:
        execute(
            text(f"ALTER TABLE agents ADD COLUMN hidden BOOLEAN NOT NULL DEFAULT {false_literal}")
        )


def _ensure_user_management_columns(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        user_columns = {column["name"] for column in inspector.get_columns("users")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "is_active" not in user_columns:
        execute(text("ALTER TABLE users ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT 1"))
    if "updated_at" not in user_columns:
        execute(text("ALTER TABLE users ADD COLUMN updated_at TIMESTAMP WITH TIME ZONE"))
    if "last_login_at" not in user_columns:
        execute(text("ALTER TABLE users ADD COLUMN last_login_at TIMESTAMP WITH TIME ZONE"))
    if "disabled_at" not in user_columns:
        execute(text("ALTER TABLE users ADD COLUMN disabled_at TIMESTAMP WITH TIME ZONE"))
    if "disabled_by" not in user_columns:
        execute(text("ALTER TABLE users ADD COLUMN disabled_by VARCHAR"))
    if "avatar_image_id" not in user_columns:
        execute(text("ALTER TABLE users ADD COLUMN avatar_image_id VARCHAR"))


def _ensure_conversation_last_read_at(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("conversations")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "last_read_at" not in columns:
        execute(text("ALTER TABLE conversations ADD COLUMN last_read_at TIMESTAMP"))


def _ensure_conversation_active_executor_id(sync_conn: object) -> None:
    """Add conversations.active_executor_id (Stage 36 multi-executor agents)."""
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("conversations")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "active_executor_id" not in columns:
        execute(text("ALTER TABLE conversations ADD COLUMN active_executor_id VARCHAR"))


def _ensure_task_active_executor_id(sync_conn: object) -> None:
    """Add tasks.active_executor_id (Stage 36 task-level executor pin).

    Workflow steps each create their own conversation; without a task-level
    pin, every step would re-pick a primary executor independently. The task
    pin is the durable carrier of the agent's executor choice across all
    steps of a single task.
    """
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("tasks")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "active_executor_id" not in columns:
        execute(text("ALTER TABLE tasks ADD COLUMN active_executor_id VARCHAR"))


def _ensure_active_executor_lifecycle_columns(sync_conn: object) -> None:
    """Add active-executor assignment metadata for conversations and tasks."""

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]

    for table_name in ("conversations", "tasks"):
        try:
            columns = {column["name"] for column in inspector.get_columns(table_name)}
        except Exception:
            continue
        if "active_executor_assigned_at" not in columns:
            execute(
                text(
                    f"ALTER TABLE {table_name} "
                    "ADD COLUMN active_executor_assigned_at TIMESTAMP WITH TIME ZONE"
                )
            )
        if "active_executor_expires_at" not in columns:
            execute(
                text(
                    f"ALTER TABLE {table_name} "
                    "ADD COLUMN active_executor_expires_at TIMESTAMP WITH TIME ZONE"
                )
            )
        if "active_executor_source" not in columns:
            execute(text(f"ALTER TABLE {table_name} ADD COLUMN active_executor_source VARCHAR"))


def _ensure_executor_pin_stage3_schema(sync_conn: object) -> None:
    """Bootstrap parity for Stage 3; every operation is additive/idempotent."""
    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    for table_name in ("conversations", "tasks"):
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        if "active_executor_generation" not in columns:
            execute(
                text(
                    f"ALTER TABLE {table_name} ADD COLUMN active_executor_generation "
                    "BIGINT NOT NULL DEFAULT 0"
                )
            )
        if "active_executor_unavailable_since" not in columns:
            execute(
                text(
                    f"ALTER TABLE {table_name} ADD COLUMN active_executor_unavailable_since "
                    "TIMESTAMP WITH TIME ZONE"
                )
            )
    tables = set(inspector.get_table_names())
    if "executor_pin_transitions" not in tables:
        execute(
            text(
                "CREATE TABLE executor_pin_transitions ("
                "transition_id VARCHAR PRIMARY KEY, scope_type VARCHAR NOT NULL, "
                "scope_id VARCHAR NOT NULL, generation BIGINT NOT NULL, "
                "old_executor_id VARCHAR, new_executor_id VARCHAR NOT NULL, "
                "reason TEXT NOT NULL, state_caveat TEXT NOT NULL, notice_id VARCHAR NOT NULL UNIQUE, "
                "notice_appended_at TIMESTAMP WITH TIME ZONE, created_at TIMESTAMP WITH TIME ZONE NOT NULL)"
            )
        )
        execute(
            text(
                "CREATE UNIQUE INDEX uq_executor_pin_transition_generation "
                "ON executor_pin_transitions(scope_type, scope_id, generation)"
            )
        )
    transition_indexes = {
        index["name"] for index in inspector.get_indexes("executor_pin_transitions")
    }
    if "ix_executor_pin_transitions_notice_pending" not in transition_indexes:
        execute(
            text(
                "CREATE INDEX ix_executor_pin_transitions_notice_pending "
                "ON executor_pin_transitions(notice_appended_at)"
            )
        )
    if "executor_pin_notice_outbox" not in tables:
        execute(
            text(
                "CREATE TABLE executor_pin_notice_outbox ("
                "outbox_id VARCHAR PRIMARY KEY, transition_id VARCHAR NOT NULL UNIQUE, "
                "conversation_id VARCHAR NOT NULL, intaris_session_id VARCHAR, "
                "idempotency_key VARCHAR NOT NULL UNIQUE, user_email VARCHAR, agent_id VARCHAR, "
                "payload JSON NOT NULL, delivered_at TIMESTAMP WITH TIME ZONE, "
                "created_at TIMESTAMP WITH TIME ZONE NOT NULL, "
                "FOREIGN KEY(transition_id) REFERENCES executor_pin_transitions(transition_id) "
                "ON DELETE CASCADE)"
            )
        )
    else:
        columns = {column["name"] for column in inspector.get_columns("executor_pin_notice_outbox")}
        if "intaris_session_id" not in columns:
            execute(
                text("ALTER TABLE executor_pin_notice_outbox ADD COLUMN intaris_session_id VARCHAR")
            )
        if "idempotency_key" not in columns:
            execute(
                text("ALTER TABLE executor_pin_notice_outbox ADD COLUMN idempotency_key VARCHAR")
            )
        rows = execute(
            text("SELECT outbox_id FROM executor_pin_notice_outbox WHERE idempotency_key IS NULL")
        ).fetchall()
        for (outbox_id,) in rows:
            execute(
                text(
                    "UPDATE executor_pin_notice_outbox SET idempotency_key=:key "
                    "WHERE outbox_id=:outbox_id"
                ),
                {"key": f"executor_pin_notice:{outbox_id}", "outbox_id": outbox_id},
            )
        indexes = {index["name"] for index in inspector.get_indexes("executor_pin_notice_outbox")}
        if "uq_executor_pin_notice_outbox_idempotency_key" not in indexes:
            execute(
                text(
                    "CREATE UNIQUE INDEX uq_executor_pin_notice_outbox_idempotency_key "
                    "ON executor_pin_notice_outbox(idempotency_key)"
                )
            )
        if "user_email" not in columns:
            execute(text("ALTER TABLE executor_pin_notice_outbox ADD COLUMN user_email VARCHAR"))
        if "agent_id" not in columns:
            execute(text("ALTER TABLE executor_pin_notice_outbox ADD COLUMN agent_id VARCHAR"))
    outbox_indexes = {
        index["name"] for index in inspector.get_indexes("executor_pin_notice_outbox")
    }
    if "ix_executor_pin_notice_outbox_pending" not in outbox_indexes:
        execute(
            text(
                "CREATE INDEX ix_executor_pin_notice_outbox_pending "
                "ON executor_pin_notice_outbox(delivered_at)"
            )
        )


def _ensure_executor_runtime_state_columns(sync_conn: object) -> None:
    """Add executor runtime-state columns for existing databases."""
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("executors")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "desired_config_version" not in columns:
        execute(
            text(
                "ALTER TABLE executors ADD COLUMN desired_config_version INTEGER NOT NULL DEFAULT 0"
            )
        )
    if "applied_config_version" not in columns:
        execute(
            text(
                "ALTER TABLE executors ADD COLUMN applied_config_version INTEGER NOT NULL DEFAULT 0"
            )
        )
    if "observed_tools" not in columns:
        execute(text("ALTER TABLE executors ADD COLUMN observed_tools JSON"))
    if "runtime_metadata" not in columns:
        execute(text("ALTER TABLE executors ADD COLUMN runtime_metadata JSON"))
    if "last_observed_at" not in columns:
        execute(text("ALTER TABLE executors ADD COLUMN last_observed_at TIMESTAMP WITH TIME ZONE"))
    if "runtime_state" not in columns:
        execute(
            text(
                "ALTER TABLE executors ADD COLUMN runtime_state VARCHAR NOT NULL DEFAULT 'offline'"
            )
        )


def _ensure_executor_token_version_column(sync_conn: object) -> None:
    """Add revokable executor token version for existing databases."""
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("executors")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    if "token_version" not in columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE executors ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0")
        )


def _ensure_avatar_image_id_column(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("agents")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "avatar_image_id" not in columns:
        execute(text("ALTER TABLE agents ADD COLUMN avatar_image_id VARCHAR"))


def _ensure_skill_versioning_columns(sync_conn: object) -> None:
    """Add skill versioning columns for existing databases."""
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("skills")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "current_version_id" not in columns:
        execute(text("ALTER TABLE skills ADD COLUMN current_version_id VARCHAR"))


def _ensure_skill_linked_tools_column(sync_conn: object) -> None:
    """Add linked_tool_ids column to skills when missing."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("skills")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "linked_tool_ids" not in columns:
        execute(text("ALTER TABLE skills ADD COLUMN linked_tool_ids JSON"))


def _ensure_skill_system_column(sync_conn: object) -> None:
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("skills")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "is_system" not in columns:
        execute(text("ALTER TABLE skills ADD COLUMN is_system BOOLEAN NOT NULL DEFAULT FALSE"))


def _ensure_skill_decomposition_columns(sync_conn: object) -> None:
    """Add skill decomposition columns to skill_versions when missing."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("skill_versions")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "steps" not in columns:
        execute(text("ALTER TABLE skill_versions ADD COLUMN steps JSON"))
    if "linked_tool_ids" not in columns:
        execute(text("ALTER TABLE skill_versions ADD COLUMN linked_tool_ids JSON"))
    if "decomposition_source_hash" not in columns:
        execute(text("ALTER TABLE skill_versions ADD COLUMN decomposition_source_hash VARCHAR"))


def _ensure_schedule_extended_columns(sync_conn: object) -> None:
    """Add schedule type, error tracking, and completion delivery columns."""
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("schedules")}
    except Exception:
        return  # table doesn't exist yet (create_all will handle it)
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "description" not in columns:
        execute(text("ALTER TABLE schedules ADD COLUMN description TEXT"))
    if "schedule_type" not in columns:
        execute(
            text("ALTER TABLE schedules ADD COLUMN schedule_type VARCHAR NOT NULL DEFAULT 'cron'")
        )
    if "interval_seconds" not in columns:
        execute(text("ALTER TABLE schedules ADD COLUMN interval_seconds INTEGER"))
    if "one_shot_at" not in columns:
        execute(text("ALTER TABLE schedules ADD COLUMN one_shot_at TIMESTAMP WITH TIME ZONE"))
    if "timezone" not in columns:
        execute(text("ALTER TABLE schedules ADD COLUMN timezone VARCHAR NOT NULL DEFAULT 'UTC'"))
    if "skill_id" not in columns:
        execute(text("ALTER TABLE schedules ADD COLUMN skill_id VARCHAR"))
    if "max_concurrent_runs" not in columns:
        execute(
            text("ALTER TABLE schedules ADD COLUMN max_concurrent_runs INTEGER NOT NULL DEFAULT 1")
        )
    if "delete_after_run" not in columns:
        execute(
            text("ALTER TABLE schedules ADD COLUMN delete_after_run BOOLEAN NOT NULL DEFAULT false")
        )
    if "retry_failed_tasks" not in columns:
        execute(
            text(
                "ALTER TABLE schedules ADD COLUMN retry_failed_tasks BOOLEAN NOT NULL DEFAULT false"
            )
        )
    if "fail_paused_task_on_next_fire" not in columns:
        execute(
            text(
                "ALTER TABLE schedules ADD COLUMN fail_paused_task_on_next_fire "
                "BOOLEAN NOT NULL DEFAULT true"
            )
        )
    if "last_run_status" not in columns:
        execute(text("ALTER TABLE schedules ADD COLUMN last_run_status VARCHAR"))
    if "last_terminal_task_id" not in columns:
        execute(text("ALTER TABLE schedules ADD COLUMN last_terminal_task_id VARCHAR"))
    if "consecutive_errors" not in columns:
        execute(
            text("ALTER TABLE schedules ADD COLUMN consecutive_errors INTEGER NOT NULL DEFAULT 0")
        )
    if "disabled_reason" not in columns:
        execute(text("ALTER TABLE schedules ADD COLUMN disabled_reason TEXT"))
    if "completion_mode_family" not in columns:
        execute(
            text(
                "ALTER TABLE schedules ADD COLUMN completion_mode_family VARCHAR NOT NULL DEFAULT 'default'"
            )
        )
    if "allow_silent_completion" not in columns:
        execute(
            text(
                "ALTER TABLE schedules ADD COLUMN allow_silent_completion BOOLEAN NOT NULL DEFAULT false"
            )
        )
    if "interaction_mode_override" not in columns:
        execute(
            text(
                "ALTER TABLE schedules ADD COLUMN interaction_mode_override VARCHAR DEFAULT 'none'"
            )
        )
    if "suppress_empty" in columns:
        execute(
            text(
                "UPDATE schedules SET allow_silent_completion = suppress_empty "
                "WHERE allow_silent_completion = false"
            )
        )
    # Make cron_expr nullable (PostgreSQL: drop NOT NULL constraint).
    # Idempotent — if already nullable, it's a no-op.
    # SQLite doesn't support ALTER COLUMN; create_all handles it there.
    import contextlib

    with contextlib.suppress(Exception):
        execute(text("ALTER TABLE schedules ALTER COLUMN cron_expr DROP NOT NULL"))
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_schedules_owner_run_status_updated "
            "ON schedules (created_by, last_run_status, updated_at)"
        )
    )


def _ensure_mcp_server_headers_column(sync_conn: object) -> None:
    """Add HTTP headers column for MCP server configs."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("mcp_servers")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "headers" not in columns:
        execute(text("ALTER TABLE mcp_servers ADD COLUMN headers JSON"))


def _ensure_mcp_oauth_schema(sync_conn: object) -> None:
    """Add MCP OAuth config column and encrypted token/transaction tables."""

    from cognis.store.models import MCPOAuthTokenRow, MCPOAuthTransactionRow

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("mcp_servers")}
    except Exception:
        columns = set()
    execute = sync_conn.execute  # type: ignore[attr-defined]
    if columns and "auth_config" not in columns:
        execute(text("ALTER TABLE mcp_servers ADD COLUMN auth_config JSON"))
    _create_model_table(MCPOAuthTokenRow, sync_conn)
    _create_model_table(MCPOAuthTransactionRow, sync_conn)
    try:
        token_columns = {column["name"] for column in inspector.get_columns("mcp_oauth_tokens")}
    except Exception:
        token_columns = set()
    dialect_name = getattr(getattr(sync_conn, "dialect", None), "name", "")
    timestamp_type = "TIMESTAMP WITH TIME ZONE" if dialect_name == "postgresql" else "TIMESTAMP"
    additions = {
        "refresh_failure_count": "INTEGER NOT NULL DEFAULT 0",
        "next_refresh_attempt_at": timestamp_type,
        "last_refresh_error_code": "VARCHAR",
        "last_refresh_error_description": "TEXT",
        "last_refresh_error_at": timestamp_type,
    }
    for name, sql_type in additions.items():
        if token_columns and name not in token_columns:
            execute(text(f"ALTER TABLE mcp_oauth_tokens ADD COLUMN {name} {sql_type}"))
    for index in _model_table(MCPOAuthTokenRow).indexes:
        index.create(bind=_as_connection(sync_conn), checkfirst=True)
    try:
        transaction_columns = {
            column["name"] for column in inspector.get_columns("mcp_oauth_transactions")
        }
    except Exception:
        transaction_columns = set()
    transaction_additions = {
        "terminal_cleanup_required": "BOOLEAN NOT NULL DEFAULT FALSE",
        "terminal_notification_resolved_at": timestamp_type,
        "terminal_reconfigure_applied_at": timestamp_type,
        "terminal_reconfigure_completed_at": timestamp_type,
    }
    for name, sql_type in transaction_additions.items():
        if transaction_columns and name not in transaction_columns:
            execute(text(f"ALTER TABLE mcp_oauth_transactions ADD COLUMN {name} {sql_type}"))
    for index in _model_table(MCPOAuthTransactionRow).indexes:
        index.create(bind=_as_connection(sync_conn), checkfirst=True)


def _ensure_system_override_tables(sync_conn: object) -> None:
    """Create per-user system override tables when missing."""

    from cognis.store.models import SystemAgentOverride, SystemWorkflowOverride

    _create_model_table(SystemAgentOverride, sync_conn)
    _create_model_table(SystemWorkflowOverride, sync_conn)


def _ensure_task_execution_paths(sync_conn: object) -> None:
    """Add working-directory columns to tasks when missing."""

    from sqlalchemy import inspect, text

    connection = _as_connection(sync_conn)
    inspector = inspect(connection)
    columns = {column["name"] for column in inspector.get_columns("tasks")}
    execute = connection.execute
    if "workspace_root" not in columns:
        execute(text("ALTER TABLE tasks ADD COLUMN workspace_root TEXT"))
    if "working_directory" not in columns:
        execute(text("ALTER TABLE tasks ADD COLUMN working_directory TEXT"))


def _ensure_agent_profile_columns(sync_conn: object) -> None:
    """Add per-agent runtime profile columns where execution is selected."""

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]

    def columns_for(table_name: str) -> set[str]:
        try:
            return {column["name"] for column in inspector.get_columns(table_name)}
        except Exception:
            return set()

    agent_columns = columns_for("agents")
    if agent_columns and "agent_profiles" not in agent_columns:
        execute(text("ALTER TABLE agents ADD COLUMN agent_profiles JSON"))
    if agent_columns and "default_agent_profile_id" not in agent_columns:
        execute(text("ALTER TABLE agents ADD COLUMN default_agent_profile_id VARCHAR"))

    for table_name in ("conversations", "sessions", "tasks", "step_runs", "schedules"):
        columns = columns_for(table_name)
        if columns and "agent_profile_id" not in columns:
            execute(text(f"ALTER TABLE {table_name} ADD COLUMN agent_profile_id VARCHAR"))

    managed_link_columns = columns_for("managed_conversation_links")
    if managed_link_columns and "target_agent_profile_id" not in managed_link_columns:
        execute(
            text(
                "ALTER TABLE managed_conversation_links ADD COLUMN target_agent_profile_id VARCHAR"
            )
        )

    channel_account_columns = columns_for("channel_accounts")
    if channel_account_columns and "default_agent_profile_id" not in channel_account_columns:
        execute(text("ALTER TABLE channel_accounts ADD COLUMN default_agent_profile_id VARCHAR"))


def _ensure_managed_conversation_lineage(sync_conn: object) -> None:
    """Add managed-conversation lifecycle and lineage columns when missing."""

    inspector = cast(Any, inspect(sync_conn))
    if not inspector.has_table("managed_conversation_links"):
        return
    columns = {column["name"] for column in inspector.get_columns("managed_conversation_links")}

    execute = sync_conn.execute  # type: ignore[attr-defined]
    if "parent_link_id" not in columns:
        execute(text("ALTER TABLE managed_conversation_links ADD COLUMN parent_link_id VARCHAR"))
    if "root_link_id" not in columns:
        execute(text("ALTER TABLE managed_conversation_links ADD COLUMN root_link_id VARCHAR"))
    if "depth" not in columns:
        execute(
            text(
                "ALTER TABLE managed_conversation_links ADD COLUMN depth INTEGER NOT NULL DEFAULT 1"
            )
        )
    depth_limit_added = "depth_limit" not in columns
    if depth_limit_added:
        execute(
            text(
                "ALTER TABLE managed_conversation_links "
                "ADD COLUMN depth_limit INTEGER NOT NULL DEFAULT 1"
            )
        )
    if "last_result_turn_id" not in columns:
        execute(
            text("ALTER TABLE managed_conversation_links ADD COLUMN last_result_turn_id VARCHAR")
        )
    for column_name in (
        "handoff_state",
        "handoff_target_turn_id",
        "handoff_controller_session_id",
        "handoff_controller_turn_id",
        "handoff_tool_call_id",
    ):
        if column_name not in columns:
            execute(
                text(f"ALTER TABLE managed_conversation_links ADD COLUMN {column_name} VARCHAR")
            )

    execute(
        text(
            "UPDATE managed_conversation_links "
            "SET root_link_id = link_id, depth = 1 "
            "WHERE root_link_id IS NULL"
        )
    )
    if depth_limit_added:
        execute(
            text(
                "UPDATE managed_conversation_links "
                "SET depth_limit = COALESCE(("
                "SELECT MAX(descendant.depth) FROM managed_conversation_links AS descendant "
                "WHERE descendant.root_link_id = managed_conversation_links.root_link_id"
                "), depth, 1)"
            )
        )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_managed_conversation_links_parent_link "
            "ON managed_conversation_links (parent_link_id)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_managed_conversation_links_root_depth "
            "ON managed_conversation_links (root_link_id, depth)"
        )
    )
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_managed_conversation_links_handoff_owner "
            "ON managed_conversation_links "
            "(handoff_state, handoff_controller_session_id, handoff_controller_turn_id)"
        )
    )
    columns = {column["name"] for column in inspector.get_columns("managed_conversation_links")}
    if {"user_email", "controller_session_id", "link_id"} <= columns:
        execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_managed_conversation_links_owner_controller_session "
                "ON managed_conversation_links (user_email, controller_session_id, link_id)"
            )
        )


def _ensure_managed_channel_foundation(sync_conn: object) -> None:
    """Add managed-channel columns and create the foundation tables."""

    from cognis.store.models import (
        ChannelContextConsumptionRow,
        ChannelInboundLedgerRow,
        ManagedChannelBinding,
        ManagedConversationSignal,
    )

    inspector = cast(Any, inspect(sync_conn))
    if inspector.has_table("managed_conversation_links"):
        columns = {column["name"] for column in inspector.get_columns("managed_conversation_links")}
        execute = sync_conn.execute  # type: ignore[attr-defined]
        if "kind" not in columns:
            execute(
                text(
                    "ALTER TABLE managed_conversation_links "
                    "ADD COLUMN kind VARCHAR NOT NULL DEFAULT 'agent'"
                )
            )
        if "completion_policy" not in columns:
            execute(
                text(
                    "ALTER TABLE managed_conversation_links "
                    "ADD COLUMN completion_policy VARCHAR NOT NULL DEFAULT 'turn'"
                )
            )
        if "owner_epoch" not in columns:
            execute(
                text(
                    "ALTER TABLE managed_conversation_links "
                    "ADD COLUMN owner_epoch BIGINT NOT NULL DEFAULT 1"
                )
            )
        if "creation_policy_snapshot" not in columns:
            execute(
                text(
                    "ALTER TABLE managed_conversation_links "
                    "ADD COLUMN creation_policy_snapshot JSON"
                )
            )
        if {"user_email", "kind", "conversation_state"}.issubset(
            columns | {"kind", "completion_policy", "owner_epoch", "creation_policy_snapshot"}
        ):
            execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_managed_conversation_links_user_kind_state "
                    "ON managed_conversation_links (user_email, kind, conversation_state)"
                )
            )

    for model in (
        ManagedConversationSignal,
        ManagedChannelBinding,
        ChannelInboundLedgerRow,
        ChannelContextConsumptionRow,
    ):
        cast(Any, model.__table__).create(bind=sync_conn, checkfirst=True)


def _ensure_channel_observed_targets(sync_conn: object) -> None:
    """Create the observed-target table after its account dependencies."""

    from cognis.store.models import ChannelObservedTargetRow

    cast(Any, ChannelObservedTargetRow.__table__).create(bind=sync_conn, checkfirst=True)


def _ensure_managed_channel_lifecycle_columns(sync_conn: object) -> None:
    """Add target identity and outbox fencing columns idempotently."""

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    additions = {
        "managed_channel_bindings": (("channel_type", "VARCHAR NOT NULL DEFAULT ''"),),
        "channel_observed_targets": (
            ("thread_id", "VARCHAR"),
            ("sender_id", "VARCHAR"),
        ),
        "channel_delivery_outbox": (
            ("managed_binding_id", "VARCHAR"),
            ("managed_binding_version", "BIGINT"),
            ("managed_owner_epoch", "BIGINT"),
        ),
    }
    for table_name, columns in additions.items():
        if not inspector.has_table(table_name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table_name)}
        for column_name, sql_type in columns:
            if column_name not in existing:
                execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {sql_type}"))
    if inspector.has_table("channel_delivery_outbox"):
        execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_channel_delivery_managed_fence "
                "ON channel_delivery_outbox "
                "(managed_binding_id, managed_binding_version, managed_owner_epoch)"
            )
        )


def _ensure_managed_channel_resume_columns(sync_conn: object) -> None:
    """Add durable resume-correlation columns idempotently."""

    inspector = cast(Any, inspect(sync_conn))
    if not inspector.has_table("managed_conversation_signals"):
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]
    existing = {column["name"] for column in inspector.get_columns("managed_conversation_signals")}
    additions = (
        ("resume_request_id", "VARCHAR"),
        ("resume_turn_id", "VARCHAR"),
        ("resume_prepared_at", "TIMESTAMP"),
        ("resume_admitted_at", "TIMESTAMP"),
        ("resume_terminal_status", "VARCHAR"),
    )
    for column_name, sql_type in additions:
        if column_name not in existing:
            execute(
                text(
                    f"ALTER TABLE managed_conversation_signals ADD COLUMN {column_name} {sql_type}"
                )
            )
    execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_managed_signal_resume_request "
            "ON managed_conversation_signals (resume_request_id)"
        )
    )


def _ensure_managed_channel_fence_columns(sync_conn: object) -> None:
    """Add durable send leases and signal correlation idempotently."""

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    timestamp_type = (
        "TIMESTAMP WITH TIME ZONE"
        if sync_conn.dialect.name == "postgresql"  # type: ignore[attr-defined]
        else "DATETIME"
    )
    additions = {
        "managed_conversation_signals": (("source_turn_id", "VARCHAR"),),
        "managed_channel_bindings": (
            ("delivery_lease_token", "VARCHAR"),
            ("delivery_lease_version", "BIGINT"),
            ("delivery_lease_owner_epoch", "BIGINT"),
            ("delivery_lease_expires_at", timestamp_type),
        ),
    }
    for table_name, columns in additions.items():
        if not inspector.has_table(table_name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table_name)}
        for column_name, sql_type in columns:
            if column_name not in existing:
                execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {sql_type}"))
    if inspector.has_table("managed_conversation_signals"):
        execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_managed_signal_source_turn "
                "ON managed_conversation_signals "
                "(link_id, owner_epoch, source_turn_id, kind)"
            )
        )


def _ensure_group_context_columns(sync_conn: object) -> None:
    """Add bounded group-context ordering and admission columns idempotently."""

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    ledger_table = "channel_inbound_ledger"
    if inspector.has_table(ledger_table):
        existing = {column["name"] for column in inspector.get_columns(ledger_table)}
        consumption_additions = (
            ("observed_at", "TIMESTAMP WITH TIME ZONE"),
            ("ordering_key", "VARCHAR"),
            ("ordering_source", "VARCHAR NOT NULL DEFAULT 'observed'"),
            ("retain_until", "TIMESTAMP WITH TIME ZONE"),
        )
        for column_name, sql_type in consumption_additions:
            if column_name not in existing:
                execute(text(f"ALTER TABLE {ledger_table} ADD COLUMN {column_name} {sql_type}"))
        execute(
            text(
                "UPDATE channel_inbound_ledger "
                "SET observed_at = created_at "
                "WHERE observed_at IS NULL"
            )
        )
        execute(
            text(
                "UPDATE channel_inbound_ledger "
                "SET ordering_key = CAST(occurred_at AS VARCHAR) || ':' || inbound_id "
                "WHERE ordering_key IS NULL"
            )
        )
        execute(text("DROP INDEX IF EXISTS ix_channel_inbound_ledger_context"))
        execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_channel_inbound_ledger_context "
                "ON channel_inbound_ledger "
                "(account_id, chat_id, thread_key, ordering_key, message_id)"
            )
        )
        execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_channel_inbound_ledger_retention "
                "ON channel_inbound_ledger (binding_id, retain_until)"
            )
        )

    consumption_table = "channel_context_consumptions"
    if inspector.has_table(consumption_table):
        existing = {column["name"] for column in inspector.get_columns(consumption_table)}
        additions = (
            ("usage", "VARCHAR NOT NULL DEFAULT 'context'"),
            ("trigger_inbound_id", "VARCHAR"),
            ("admitted_turn_id", "VARCHAR"),
        )
        for column_name, sql_type in additions:
            if column_name not in existing:
                execute(
                    text(f"ALTER TABLE {consumption_table} ADD COLUMN {column_name} {sql_type}")
                )
        execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_channel_context_consumptions_admission "
                "ON channel_context_consumptions (admitted_turn_id, state)"
            )
        )


def _ensure_task_completion_delivery_columns(sync_conn: object) -> None:
    """Add task completion delivery policy and applied mode columns."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("tasks")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "completion_mode_family" not in columns:
        execute(
            text(
                "ALTER TABLE tasks ADD COLUMN completion_mode_family VARCHAR NOT NULL DEFAULT 'default'"
            )
        )
    if "allow_silent_completion" not in columns:
        execute(
            text(
                "ALTER TABLE tasks ADD COLUMN allow_silent_completion BOOLEAN NOT NULL DEFAULT false"
            )
        )
    if "applied_completion_mode" not in columns:
        execute(text("ALTER TABLE tasks ADD COLUMN applied_completion_mode VARCHAR"))
    if "applied_completion_reason" not in columns:
        execute(text("ALTER TABLE tasks ADD COLUMN applied_completion_reason TEXT"))


def _ensure_task_interaction_override_columns(sync_conn: object) -> None:
    """Add per-task interaction override storage when missing."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("tasks")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "interaction_mode_override" not in columns:
        execute(text("ALTER TABLE tasks ADD COLUMN interaction_mode_override VARCHAR"))


def _ensure_step_profile_reference_columns(sync_conn: object) -> None:
    """Add the task, schedule and conversation step-profile references (migration 200)."""

    inspector = cast(Any, inspect(sync_conn))
    execute = sync_conn.execute  # type: ignore[attr-defined]
    for table in ("tasks", "schedules", "conversations"):
        try:
            columns = {column["name"] for column in inspector.get_columns(table)}
        except Exception:
            continue
        if "step_profile_id" not in columns:
            execute(text(f"ALTER TABLE {table} ADD COLUMN step_profile_id VARCHAR"))


def _ensure_task_escalation_timeout_column(sync_conn: object) -> None:
    """Support optional task-level escalation deadlines on existing databases."""
    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("tasks")}
    except Exception:
        return
    if "escalation_timeout_seconds" not in columns:
        sync_conn.execute(  # type: ignore[attr-defined]
            text("ALTER TABLE tasks ADD COLUMN escalation_timeout_seconds INTEGER")
        )


def _ensure_step_run_execution_paths(sync_conn: object) -> None:
    """Add working-directory columns to step_runs when missing."""

    from sqlalchemy import inspect, text

    connection = _as_connection(sync_conn)
    inspector = inspect(connection)
    columns = {column["name"] for column in inspector.get_columns("step_runs")}
    execute = connection.execute
    if "workspace_root" not in columns:
        execute(text("ALTER TABLE step_runs ADD COLUMN workspace_root TEXT"))
    if "working_directory" not in columns:
        execute(text("ALTER TABLE step_runs ADD COLUMN working_directory TEXT"))


def _ensure_deliverables_table(sync_conn: object) -> None:
    """Create/upgrade the deliverables table when missing."""

    from cognis.store.models import DeliverableRow

    _create_model_table(DeliverableRow, sync_conn)
    inspector = cast(Any, inspect(sync_conn))
    column_info = {column["name"]: column for column in inspector.get_columns("deliverables")}
    columns = set(column_info)
    execute = sync_conn.execute  # type: ignore[attr-defined]
    step_run_column = column_info.get("step_run_id")
    if step_run_column is not None and step_run_column.get("nullable") is False:
        _make_deliverables_step_run_nullable(sync_conn)
    content_column = column_info.get("content")
    if content_column is not None and content_column.get("nullable") is False:
        _make_legacy_deliverables_content_nullable(sync_conn)
    for name, ddl in {
        "conversation_id": "ALTER TABLE deliverables ADD COLUMN conversation_id VARCHAR",
        "session_id": "ALTER TABLE deliverables ADD COLUMN session_id VARCHAR",
        "turn_id": "ALTER TABLE deliverables ADD COLUMN turn_id VARCHAR",
        "storage_namespace": "ALTER TABLE deliverables ADD COLUMN storage_namespace VARCHAR NOT NULL DEFAULT 'deliverables'",
        "storage_object_id": "ALTER TABLE deliverables ADD COLUMN storage_object_id VARCHAR NOT NULL DEFAULT ''",
        "content_key": "ALTER TABLE deliverables ADD COLUMN content_key VARCHAR NOT NULL DEFAULT 'content.md'",
        "content_mime": "ALTER TABLE deliverables ADD COLUMN content_mime VARCHAR NOT NULL DEFAULT 'text/markdown'",
        "content_size": "ALTER TABLE deliverables ADD COLUMN content_size INTEGER NOT NULL DEFAULT 0",
        "content_hash": "ALTER TABLE deliverables ADD COLUMN content_hash VARCHAR NOT NULL DEFAULT ''",
        "rich_key": "ALTER TABLE deliverables ADD COLUMN rich_key VARCHAR",
        "rich_size": "ALTER TABLE deliverables ADD COLUMN rich_size INTEGER",
        "rich_hash": "ALTER TABLE deliverables ADD COLUMN rich_hash VARCHAR",
        "outputs_key": "ALTER TABLE deliverables ADD COLUMN outputs_key VARCHAR",
        "outputs_mime": "ALTER TABLE deliverables ADD COLUMN outputs_mime VARCHAR",
        "outputs_size": "ALTER TABLE deliverables ADD COLUMN outputs_size INTEGER",
        "outputs_hash": "ALTER TABLE deliverables ADD COLUMN outputs_hash VARCHAR",
        "validation_warnings": "ALTER TABLE deliverables ADD COLUMN validation_warnings JSON",
        "render_metadata": "ALTER TABLE deliverables ADD COLUMN render_metadata JSON",
        "export_metadata": "ALTER TABLE deliverables ADD COLUMN export_metadata JSON",
        "html_cache_key": "ALTER TABLE deliverables ADD COLUMN html_cache_key VARCHAR",
        "pdf_cache_key": "ALTER TABLE deliverables ADD COLUMN pdf_cache_key VARCHAR",
    }.items():
        if name not in columns:
            execute(text(ddl))
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_deliverables_conversation_scope "
            "ON deliverables (conversation_id, session_id, turn_id)"
        )
    )
    _ensure_deliverable_revision_columns(sync_conn)


def _ensure_deliverable_revision_columns(sync_conn: object) -> None:
    """Add revision lineage columns, backfill, and lineage indexes idempotently."""

    from cognis.store.models import DELIVERABLE_LIVE_SUPERSEDES_PREDICATE

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("deliverables")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]
    if "lineage_id" not in columns:
        execute(text("ALTER TABLE deliverables ADD COLUMN lineage_id VARCHAR"))
    if "revision" not in columns:
        execute(text("ALTER TABLE deliverables ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"))
    if "supersedes_deliverable_id" not in columns:
        execute(text("ALTER TABLE deliverables ADD COLUMN supersedes_deliverable_id VARCHAR"))
    execute(text("UPDATE deliverables SET lineage_id = deliverable_id WHERE lineage_id IS NULL"))
    execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_deliverables_lineage "
            "ON deliverables (lineage_id, revision)"
        )
    )
    if "status" not in columns:
        # Pre-lifecycle legacy tables cannot express the live-revision predicate.
        return
    execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_deliverables_live_supersedes "
            "ON deliverables (supersedes_deliverable_id) "
            f"WHERE {DELIVERABLE_LIVE_SUPERSEDES_PREDICATE}"
        )
    )


def _make_deliverables_step_run_nullable(sync_conn: object) -> None:
    """Allow direct-chat deliverables by relaxing legacy step_run_id nullability."""

    _make_deliverables_column_nullable(
        sync_conn,
        column_name="step_run_id",
        existing_type=sa.String(),
    )


def _make_legacy_deliverables_content_nullable(sync_conn: object) -> None:
    """Stop obsolete inline payload constraints from rejecting metadata-only rows."""

    _make_deliverables_column_nullable(
        sync_conn,
        column_name="content",
        existing_type=sa.Text(),
    )


def _make_deliverables_column_nullable(
    sync_conn: object,
    *,
    column_name: str,
    existing_type: Any,
) -> None:
    """Relax a known legacy deliverables column across supported database dialects."""

    dialect_name = sync_conn.dialect.name  # type: ignore[attr-defined]
    execute = sync_conn.execute  # type: ignore[attr-defined]
    alter_statement = {
        "step_run_id": text("ALTER TABLE deliverables ALTER COLUMN step_run_id DROP NOT NULL"),
        "content": text("ALTER TABLE deliverables ALTER COLUMN content DROP NOT NULL"),
    }[column_name]
    if dialect_name == "postgresql":
        execute(alter_statement)
        return
    if dialect_name == "sqlite":
        from alembic.operations import Operations
        from alembic.runtime.migration import MigrationContext

        context = MigrationContext.configure(_as_connection(sync_conn))
        with Operations(context).batch_alter_table("deliverables") as batch:
            batch.alter_column(column_name, existing_type=existing_type, nullable=True)
        return
    execute(alter_statement)


def _ensure_step_run_deliverable_columns(sync_conn: object) -> None:
    """Add deliverable tracking columns to step_runs when missing."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("step_runs")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "deliverable_id" not in columns:
        execute(text("ALTER TABLE step_runs ADD COLUMN deliverable_id VARCHAR"))
    if "require_deliverable" not in columns:
        execute(text("ALTER TABLE step_runs ADD COLUMN require_deliverable BOOLEAN"))


def _ensure_step_run_runtime_info_column(sync_conn: object) -> None:
    """Add runtime diagnostics to step_runs when missing."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("step_runs")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "runtime_info" not in columns:
        execute(text("ALTER TABLE step_runs ADD COLUMN runtime_info JSON"))


def _ensure_workflow_lifecycle_columns(sync_conn: object) -> None:
    """Add lifecycle fields to workflows when missing."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("workflows")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "lifecycle" not in columns:
        execute(
            text("ALTER TABLE workflows ADD COLUMN lifecycle VARCHAR NOT NULL DEFAULT 'persistent'")
        )
    if "archived_at" not in columns:
        execute(text("ALTER TABLE workflows ADD COLUMN archived_at TIMESTAMP WITH TIME ZONE"))


def _ensure_system_agent_override_columns(sync_conn: object) -> None:
    """Add missing runtime override columns to system agent overrides."""

    inspector = cast(Any, inspect(sync_conn))
    try:
        columns = {column["name"] for column in inspector.get_columns("system_agent_overrides")}
    except Exception:
        return
    execute = sync_conn.execute  # type: ignore[attr-defined]

    if "skills_override" not in columns:
        execute(text("ALTER TABLE system_agent_overrides ADD COLUMN skills_override JSON"))
    if "tools_override" not in columns:
        execute(text("ALTER TABLE system_agent_overrides ADD COLUMN tools_override JSON"))
    if "permissions_override" not in columns:
        execute(text("ALTER TABLE system_agent_overrides ADD COLUMN permissions_override JSON"))
    if "agent_profiles_override" not in columns:
        execute(text("ALTER TABLE system_agent_overrides ADD COLUMN agent_profiles_override JSON"))
    if "default_agent_profile_id_override" not in columns:
        execute(
            text(
                "ALTER TABLE system_agent_overrides "
                "ADD COLUMN default_agent_profile_id_override VARCHAR"
            )
        )


async def _ensure_system_user(session: AsyncSession) -> None:
    """Create the system user if it doesn't exist (for FK integrity)."""
    from cognis.store.models import User

    now = datetime.now(UTC)
    await insert_row_if_absent(
        session,
        _model_table(User),
        {
            "email": SYSTEM_USER_EMAIL,
            "name": "System",
            "role": "system",
            "is_active": True,
            "created_at": now,
            "updated_at": now,
        },
        index_elements=["email"],
    )


async def seed_system_agents(session: AsyncSession) -> None:
    """Upsert system agent rows into the DB for FK integrity.

    System agents are defined as Python constants in AgentRegistry.
    The DB rows exist solely so that FK constraints (e.g. conversations.agent_id)
    work when a workflow step uses a system agent. The AgentRegistry still
    treats Python constants as authoritative.
    """
    from cognis.core.agent_registry import SYSTEM_AGENTS
    from cognis.store.models import Agent

    await _ensure_system_user(session)

    for agent_def in SYSTEM_AGENTS.values():
        now = datetime.now(UTC)
        await insert_row_if_absent(
            session,
            _model_table(Agent),
            {
                "agent_id": agent_def.agent_id,
                "owner_email": SYSTEM_USER_EMAIL,
                "name": agent_def.name,
                "description": agent_def.description,
                "system_prompt": agent_def.system_prompt,
                "tools": agent_def.tools if isinstance(agent_def.tools, dict) else None,
                "agent_type": agent_def.agent_type,
                "is_system": True,
                "hidden": agent_def.hidden,
                "status": "active",
                "created_at": now,
                "updated_at": now,
            },
            index_elements=["agent_id"],
        )
        existing = await session.execute(select(Agent).where(Agent.agent_id == agent_def.agent_id))
        row = existing.scalar_one_or_none()
        assert row is not None
        row.owner_email = SYSTEM_USER_EMAIL
        row.name = agent_def.name
        row.description = agent_def.description
        row.system_prompt = agent_def.system_prompt
        row.tools = agent_def.tools if isinstance(agent_def.tools, dict) else None
        row.agent_type = agent_def.agent_type
        row.is_system = True
        row.hidden = agent_def.hidden
        row.status = "active"
    await session.flush()


async def seed_default_settings(session: AsyncSession) -> None:
    """Seed application settings into the settings table.

    Only inserts defaults for keys that do not already exist.  Existing
    values (e.g. executor flags changed via the UI) are never overwritten.
    """
    for key, (category, value) in DEFAULT_SETTINGS.items():
        await insert_row_if_absent(
            session,
            _model_table(Setting),
            {
                "key": key,
                "value": value,
                "category": category,
                "updated_at": datetime.now(UTC),
            },
            index_elements=["key"],
        )


async def seed_builtin_management_skills(session: AsyncSession) -> None:
    """Seed first-party Cognis management skills if they do not exist."""

    import asyncio

    from cognis.core.system_skill_assets import load_system_skill_assets
    from cognis.store.models import SkillRow
    from cognis.store.queries import create_skill_asset
    from cognis.tools.skill_service import derive_program_tools_from_files

    for skill in _BUILTIN_MANAGEMENT_SKILLS:
        defaults = get_system_skill_default(str(skill["skill_id"]))
        assert defaults is not None
        skill_id = str(skill["skill_id"])
        skill_assets = await asyncio.to_thread(load_system_skill_assets, skill_id)
        asset_manifest = [asset for asset, _ in skill_assets]
        now = datetime.now(UTC)
        linked_tool_ids = cast(list[object], defaults.get("linked_tool_ids") or [])
        tags = cast(list[object], defaults["tags"])
        steps = cast(list[dict[str, Any]] | None, defaults.get("steps"))
        await insert_row_if_absent(
            session,
            _model_table(SkillRow),
            {
                "skill_id": skill_id,
                "name": str(defaults["name"]),
                "description": (
                    str(defaults["description"])
                    if defaults.get("description") is not None
                    else None
                ),
                "instructions": str(defaults["instructions"]),
                "tools": defaults.get("tools"),
                "linked_tool_ids": [str(tool_id) for tool_id in linked_tool_ids],
                "prompt_templates": defaults.get("prompt_templates"),
                "tags": list(tags),
                "auto_load": bool(defaults.get("auto_load", False)),
                "is_system": True,
                "source": "db",
                "owner_email": None,
                "created_at": now,
                "updated_at": now,
            },
            index_elements=["skill_id"],
        )
        result = await session.execute(
            select(SkillRow).where(SkillRow.skill_id == skill_id).with_for_update()
        )
        existing = result.scalar_one()
        if existing.owner_email is not None:
            continue
        updates: dict[str, object] = {
            "is_system": True,
            "auto_load": bool(defaults.get("auto_load", False)),
            "name": defaults["name"],
            "description": defaults["description"],
            "instructions": defaults["instructions"],
            "tools": defaults["tools"],
            "prompt_templates": defaults["prompt_templates"],
            "tags": defaults["tags"],
            "linked_tool_ids": [str(tool_id) for tool_id in linked_tool_ids],
        }
        for key, value in updates.items():
            setattr(existing, key, value)
        version_tools = [
            *(existing.tools or []),
            *derive_program_tools_from_files(
                {asset["filename"]: content for asset, content in skill_assets}, existing.tools
            ),
        ]
        content_hash = compute_content_hash(
            existing.instructions,
            version_tools,
            existing.linked_tool_ids,
            existing.prompt_templates,
            steps=steps,
            asset_manifest=asset_manifest,
        )
        current_version = (
            await get_skill_version(session, existing.current_version_id)
            if existing.current_version_id is not None
            else None
        )
        if current_version is not None and current_version.content_hash == content_hash:
            continue
        version_row = await create_skill_version(
            session,
            skill_id=existing.skill_id,
            version_number=await get_next_version_number(session, existing.skill_id),
            content_hash=content_hash,
            instructions=existing.instructions,
            tools=version_tools,
            linked_tool_ids=existing.linked_tool_ids,
            prompt_templates=existing.prompt_templates,
            secret_placeholders=None,
            steps=steps,
            decomposition_source_hash=None,
            asset_manifest=asset_manifest,
        )
        for asset in asset_manifest:
            await create_skill_asset(session, skill_version_id=version_row.version_id, **asset)
        await set_current_version(session, existing.skill_id, version_row.version_id)
        existing.current_version_id = version_row.version_id


async def maybe_seed_initial_admin(
    session: AsyncSession,
    config: CognisConfig,
    password_hasher: object,
) -> CognisConfig:
    """Seed initial admin from env vars if configured and no users exist."""
    if config.initial_admin_email is None or config.initial_admin_password is None:
        return config
    if await count_users(session) != 0:
        return config

    password_hash = password_hasher.hash(config.initial_admin_password)  # type: ignore[attr-defined]
    from cognis.store.models import User

    now = datetime.now(UTC)
    await insert_row_if_absent(
        session,
        _model_table(User),
        {
            "email": config.initial_admin_email,
            "name": "Admin",
            "password_hash": password_hash,
            "role": "admin",
            "is_active": True,
            "created_at": now,
            "updated_at": now,
        },
        index_elements=["email"],
    )
    os.environ.pop("COGNIS_INITIAL_ADMIN_PASSWORD", None)
    return replace(config, initial_admin_password=None)


async def _lock_initial_admin_seed(session: AsyncSession, config: CognisConfig) -> None:
    """Serialize the zero-user decision before this transaction writes users."""
    if (
        config.initial_admin_email is not None
        and config.initial_admin_password is not None
        and session.get_bind().dialect.name == "postgresql"
    ):
        await session.execute(text("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"))


async def bootstrap_runtime(
    config: CognisConfig,
    password_hasher: object,
) -> tuple[CognisConfig, AsyncEngine, async_sessionmaker[AsyncSession], SetupTokenManager]:
    """Run bootstrap and return engine/session factory/token manager."""
    ensure_data_dir(config)
    ensure_jwt_keypair(config)
    ensure_secrets_key(config)

    engine = create_engine(config.database_url)
    session_factory = create_session_factory(engine)
    if config.schema_mode == "auto":
        await run_schema_bootstrap(engine)
    else:
        schema_status = await validate_schema(engine)
        if not schema_status.compatible:
            await engine.dispose()
            raise RuntimeError(schema_status.error or "Database schema is incompatible")

    from cognis.store.step_profiles import seed_step_profiles

    async with session_factory() as session:
        await _lock_initial_admin_seed(session, config)
        await seed_default_settings(session)
        await seed_step_profiles(session)
        await seed_system_agents(session)
        await seed_builtin_management_skills(session)
        config = await maybe_seed_initial_admin(session, config, password_hasher)
        await session.commit()

    return config, engine, session_factory, SetupTokenManager()
