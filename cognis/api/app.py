"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import secrets
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from typing import Any

from fastapi import FastAPI, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

from cognis import __version__
from cognis.api.chat_v2.cached_event_store import (
    CachedSessionEventStore,
    EventCacheBounds,
    EventCachePolicy,
)
from cognis.api.chat_v2.e2e_control import router as chat_v2_e2e_control_router
from cognis.api.chat_v2.event_store import IntarisSessionEventStore
from cognis.api.chat_v2.routes import router as chat_v2_router
from cognis.api.chat_v2.shared_snapshot_cache import SharedChatSnapshotCache
from cognis.api.chat_v2.work_graph import AuthorizedWorkGraphResolver
from cognis.api.common import error_response
from cognis.api.effective_tools_preview_gate import EffectiveToolsPreviewGate
from cognis.api.executor_runtime import schedule_executor_reconfigure
from cognis.api.mcp_reconfigure import (
    schedule_mcp_server_executor_reconfigure_for_app,
)
from cognis.api.middleware import (
    AuthenticationMiddleware,
    KnowledgebaseDocumentUploadLimitMiddleware,
    UploadBodyLimitMiddleware,
)
from cognis.api.routes.agents import router as agents_router
from cognis.api.routes.app_contacts import router as app_contacts_router
from cognis.api.routes.artifact_documents import router as artifact_documents_router
from cognis.api.routes.artifacts import router as artifacts_router
from cognis.api.routes.auth import router as auth_router
from cognis.api.routes.channels import router as channels_router
from cognis.api.routes.content_lifecycle_rules import (
    router as content_lifecycle_rules_router,
)
from cognis.api.routes.conversations import router as conversations_router
from cognis.api.routes.credentials import router as credentials_router
from cognis.api.routes.dashboard import router as dashboard_router
from cognis.api.routes.deliverables import router as deliverables_router
from cognis.api.routes.escalations import router as escalations_router
from cognis.api.routes.executors import router as executors_router
from cognis.api.routes.images import router as images_router
from cognis.api.routes.images import users_router as user_avatars_router
from cognis.api.routes.inbox import router as inbox_router
from cognis.api.routes.knowledgebases import router as knowledgebases_router
from cognis.api.routes.library import router as library_router
from cognis.api.routes.local_models import router as local_models_router
from cognis.api.routes.mcp_oauth import (
    _mcp_oauth_status_payload_for_user,
    disconnect_mcp_oauth_for_user,
    emit_mcp_oauth_status_changed_for_app,
    schedule_mcp_executor_reconfigure_for_app,
)
from cognis.api.routes.mcp_oauth import (
    router as mcp_oauth_router,
)
from cognis.api.routes.notifications import attention_router
from cognis.api.routes.notifications import router as notifications_router
from cognis.api.routes.palette import router as palette_router
from cognis.api.routes.profiling import router as profiling_router
from cognis.api.routes.projects import router as projects_router
from cognis.api.routes.push import router as push_router
from cognis.api.routes.schedules import router as schedules_router
from cognis.api.routes.search import router as search_router
from cognis.api.routes.secrets import router as secrets_router
from cognis.api.routes.sessions import router as sessions_router
from cognis.api.routes.settings import router as settings_router
from cognis.api.routes.skills import router as skills_router
from cognis.api.routes.stt import router as stt_router
from cognis.api.routes.system import router as system_router
from cognis.api.routes.tasks import router as tasks_router
from cognis.api.routes.tools import router as tools_router
from cognis.api.routes.tts import router as tts_router
from cognis.api.routes.users import router as users_router
from cognis.api.routes.work import router as work_router
from cognis.api.routes.workflows import router as workflows_router
from cognis.api.runtime_support import build_shared_runtime, build_step_runtime_factory
from cognis.api.websocket import WebSocketConnectionManager, handle_websocket
from cognis.bootstrap import bootstrap_runtime
from cognis.config import load_config
from cognis.core.agent_loop import AgentLoop, PauseWaiter, SessionLock
from cognis.core.agent_registry import AgentRegistry
from cognis.core.chat_v2_runtime_relay import ChatV2RuntimeRedisRelay
from cognis.core.compaction import CompactionStrategy
from cognis.core.content_access import ContentAccessRecorder
from cognis.core.context import ContextAssembler
from cognis.core.decision import DecisionEngine
from cognis.core.event_append_invalidation import EventAppendInvalidationDispatcher
from cognis.core.events import EventBus, EventType
from cognis.core.local_model_catalog import LocalModelCatalog
from cognis.core.local_model_reconciler import LocalModelReconciler
from cognis.core.local_model_runtime import LocalModelRuntimeManager
from cognis.core.loop_watchdog import EventLoopWatchdog
from cognis.core.mcp_oauth import MCPOAuthError, MCPOAuthService
from cognis.core.observability import ObservabilityService
from cognis.core.palette import PaletteAdmission
from cognis.core.redis_service import RedisService
from cognis.core.remember_queue import RememberRetryQueue
from cognis.core.scheduler import Scheduler
from cognis.core.session import SessionManager
from cognis.core.session_cache import SessionCache
from cognis.core.shutdown import (
    ExecutorToolDrainer,
    ShutdownCallbacks,
    ShutdownCoordinator,
)
from cognis.core.step_evaluator import StepEvaluator
from cognis.core.step_profiles import StepProfileRegistry
from cognis.core.storage_stats import StorageStatsService
from cognis.core.task_queue import TaskQueue
from cognis.core.tool_classification_queue import ToolClassificationQueue
from cognis.core.tool_output_store import ToolOutputStore
from cognis.core.tool_router import ToolRouter
from cognis.core.trusted_evidence import trusted_evidence_policy_fingerprint
from cognis.core.workflow_engine import WorkflowEngine
from cognis.core.workflow_registry import WorkflowRegistry
from cognis.logging import get_logger, setup_logging
from cognis.models.config import ProviderHealth
from cognis.providers.auth.jwt import JWTAuthProvider
from cognis.providers.registry import ProviderRegistry, build_provider_registry
from cognis.security import LoginRateLimiter, RequestRateLimiter, create_password_hasher
from cognis.store.database import pool_snapshot
from cognis.ui_assets import SPAMiddleware, resolve_ui_build_dir

STARTUP_HEALTH_ATTEMPTS = 3
STARTUP_HEALTH_RETRY_DELAY_SECONDS = 0.5


def _configure_read_rate_limiters(app: FastAPI) -> None:
    for name, limit in (
        ("public_share_rate_limiter", 60),
        ("public_share_client_rate_limiter", 120),
        ("public_share_tile_rate_limiter", 600),
        ("public_share_tile_client_rate_limiter", 1200),
        ("map_tile_rate_limiter", 1200),
    ):
        setattr(
            app.state,
            name,
            RequestRateLimiter(
                read_requests_per_minute=limit,
                write_requests_per_minute=0,
                max_state_entries=10_000,
            ),
        )


def _as_int(value: object, default: int) -> int:
    return value if isinstance(value, int) else default


def _effective_api_limits(*, e2e_mode: bool, read: int, write: int) -> tuple[int, int]:
    if e2e_mode:
        return 60_000, 60_000
    return read, write


def _as_user_facing_host(host: str) -> str:
    return "localhost" if host in {"0.0.0.0", "::"} else host


def _build_user_facing_url(config: object) -> str:
    explicit = getattr(config, "public_base_url", "")
    if isinstance(explicit, str) and explicit:
        return explicit.rstrip("/")
    return f"http://{_as_user_facing_host(config.host)}:{config.port}"  # type: ignore[attr-defined]


def _ensure_artifact_signing_secret(config: object) -> str:
    key_path = Path(config.data_dir) / "artifact-signing.key"  # type: ignore[attr-defined]
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if not key_path.exists():
        key_path.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    return key_path.read_text(encoding="utf-8").strip()


def _key_fingerprint(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


async def _check_startup_provider_health(
    provider: object,
    *,
    attempts: int = STARTUP_HEALTH_ATTEMPTS,
    retry_delay_seconds: float = STARTUP_HEALTH_RETRY_DELAY_SECONDS,
) -> ProviderHealth:
    last_health = ProviderHealth(
        name=provider.__class__.__name__,
        status="degraded",
        error="health check was not executed",
    )
    bounded_attempts = max(1, attempts)
    for attempt in range(1, bounded_attempts + 1):
        try:
            last_health = await provider.health()  # type: ignore[attr-defined]
            if not isinstance(last_health, ProviderHealth):
                last_health = ProviderHealth(
                    name=provider.__class__.__name__,
                    status="degraded",
                    error="health check returned an invalid response",
                )
        except Exception as exc:
            last_health = ProviderHealth(
                name=provider.__class__.__name__,
                status="degraded",
                error=str(exc),
            )
        if last_health.status == "healthy":
            return last_health
        if attempt < bounded_attempts:
            await asyncio.sleep(retry_delay_seconds)
    return last_health


def _provider_health_note(health: ProviderHealth) -> str:
    details = health.details
    if isinstance(details, dict):
        status_code = details.get("status_code")
        if status_code is not None:
            body = details.get("body")
            return f" (HTTP {status_code}: {body})" if body else f" (HTTP {status_code})"
    if health.error:
        return f" ({health.error})"
    return ""


async def _print_startup_status(
    config: object, providers: ProviderRegistry, ui_build_dir: Path | None
) -> None:
    base_url = _build_user_facing_url(config)
    memory_health, guardrails_health = await asyncio.gather(
        _check_startup_provider_health(providers.memory),
        _check_startup_provider_health(providers.guardrails),
    )

    if getattr(config, "serve_ui", False) and ui_build_dir is not None:
        sys.stdout.write(f"\nWeb UI: {base_url}\n")
    elif getattr(config, "serve_ui", False):
        sys.stdout.write(
            "\nWeb UI assets not found — build the UI in ui/ or set COGNIS_SERVE_UI=false.\n"
        )
    else:
        sys.stdout.write("\nWeb UI: disabled (COGNIS_SERVE_UI=false)\n")

    if memory_health.status == "healthy":
        sys.stdout.write(f"Mnemory: reachable at {config.mnemory_url}\n")  # type: ignore[attr-defined]
    else:
        sys.stdout.write(
            f"Mnemory: NOT reachable at {config.mnemory_url}{_provider_health_note(memory_health)} — memory features will be unavailable\n"  # type: ignore[attr-defined]
        )

    if guardrails_health.status == "healthy":
        sys.stdout.write(f"Intaris: reachable at {config.intaris_url}\n")  # type: ignore[attr-defined]
    else:
        sys.stdout.write(
            f"Intaris: NOT reachable at {config.intaris_url}{_provider_health_note(guardrails_health)} — guardrail features will be unavailable\n"  # type: ignore[attr-defined]
        )
    sys.stdout.flush()


async def _start_optional_snapshot_warming(
    session_factory: Any,
    snapshot_warmer: Any,
    active_snapshot_reconciler: Any,
) -> None:
    """Start best-effort snapshot warming without gating controller readiness."""

    from cognis.api.chat_v2.snapshot_activity import iter_active_snapshot_conversation_ids

    try:
        async for conversation_id in iter_active_snapshot_conversation_ids(session_factory):
            snapshot_warmer.enqueue(conversation_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("startup: initial chat snapshot warming skipped", exc_info=True)
    try:
        await active_snapshot_reconciler.start()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("startup: active chat snapshot reconciler unavailable", exc_info=True)


def _schedule_optional_snapshot_warming(
    session_factory: Any,
    snapshot_warmer: Any,
    active_snapshot_reconciler: Any,
) -> asyncio.Task[None]:
    return asyncio.create_task(
        _start_optional_snapshot_warming(
            session_factory,
            snapshot_warmer,
            active_snapshot_reconciler,
        ),
        name="chat-snapshot-initial-warming",
    )


async def _cancel_optional_snapshot_warming(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


logger = get_logger(__name__)


async def _drain_turn_scheduler(
    turn_scheduler: Any,
    *,
    drain_timeout_seconds: float,
    cancel_timeout_seconds: float,
) -> dict[str, int]:
    result: dict[str, int] = await turn_scheduler.drain_active_turns(
        timeout_seconds=drain_timeout_seconds
    )
    if result["timed_out"]:
        cancellation = await turn_scheduler.interrupt_active_turns_and_wait(
            reason="controller_restart", timeout_seconds=cancel_timeout_seconds
        )
        result.update({f"cancellation_{key}": value for key, value in cancellation.items()})
    return result


async def _begin_application_drain(
    *,
    controller_runtime: Any,
    turn_scheduler: Any,
    controller_directory: Any,
    scheduler: Any,
) -> None:
    """Close local admission and continue best-effort shutdown preparation."""

    try:
        controller_runtime.begin_draining()
    except Exception:
        logger.exception(
            "shutdown admission step failed",
            extra={"extra_data": {"stage": "runtime_readiness"}},
        )
    for stage, operation in (
        ("turn_admission", turn_scheduler.begin_drain),
        ("directory_readiness", controller_directory.begin_draining),
        ("scheduler", scheduler.stop),
        ("follow_up_recovery", turn_scheduler.stop_follow_up_recovery),
    ):
        try:
            await operation()
        except Exception:
            logger.exception(
                "shutdown admission step failed",
                extra={"extra_data": {"stage": stage}},
            )


def _snapshot_warm_conversation_id(event: Any) -> str | None:
    """Return the conversation affected by a chat snapshot invalidation."""

    if event.type != EventType.CLUSTER_SCOPE_INVALIDATED:
        return None
    if event.data.get("kind") not in {
        "chat_scope_changed",
        "task_progress_changed",
    }:
        return None
    scope = event.data.get("scope")
    conversation_id = scope.get("conversation_id") if isinstance(scope, dict) else None
    return conversation_id if isinstance(conversation_id, str) else None


def _create_work_projection_callback(
    session_factory: Any,
    cluster_signals: Any,
) -> Callable[[str], Awaitable[None]]:
    """Publish best-effort live Work invalidations after projection commits."""

    async def publish_caught_up_work(conversation_id: str) -> None:
        from cognis.store.models import Conversation
        from cognis.store.work_live_invalidation import bump_live_work_revision

        async with session_factory() as session:
            conversation = await session.get(Conversation, conversation_id)
            if conversation is None:
                return
            revision = await bump_live_work_revision(
                session,
                conversation.user_email,
            )
            await session.commit()
        await cluster_signals.publish_work_invalidation(
            scope_key=f"conversation:{conversation_id}",
            user_email=conversation.user_email,
            revision=revision,
            materialized=True,
        )

    return publish_caught_up_work


def _create_work_projection_runtime(
    *,
    session_factory: Any,
    event_store: Any,
    tool_definitions: Callable[[], dict[str, Any]],
    event_read_admission: Any,
    cluster_signals: Any,
    max_pending: int,
    on_queue_overflow: Callable[[], None],
    source_preview_max_lifetime_seconds: int = 0,
) -> tuple[Any, Any]:
    """Construct Work projection publication without snapshot-warmer dependencies."""

    from cognis.api.chat_v2.post_projection_warms import PostProjectionCallbackCoalescer
    from cognis.api.chat_v2.work_materializer import WorkMaterializer

    callback = _create_work_projection_callback(session_factory, cluster_signals)
    coalescer = PostProjectionCallbackCoalescer(callback, max_entries=max_pending)

    def enqueue_publication(conversation_id: str) -> None:
        if not coalescer.enqueue(conversation_id):
            on_queue_overflow()

    materializer = WorkMaterializer(
        session_factory=session_factory,
        event_store=event_store,
        tool_definitions=tool_definitions,
        event_read_admission=event_read_admission,
        on_projection_caught_up=enqueue_publication,
        source_preview_max_lifetime_seconds=source_preview_max_lifetime_seconds,
    )
    return materializer, coalescer


def create_app(
    *,
    shutdown_coordinator: ShutdownCoordinator | None = None,
) -> FastAPI:
    config = load_config()
    shutdown_coordinator = shutdown_coordinator or ShutdownCoordinator()
    setup_logging(config.log_level, config.log_format)
    ui_build_dir = resolve_ui_build_dir() if config.serve_ui else None

    # Install LiteLLM ChatGPT Responses patches at process startup.
    # These are idempotent and safe to call unconditionally:
    # - cache passthrough: re-inserts prompt_cache_key/prompt_cache_retention
    #   after the upstream whitelist filter strips them.
    # - suppress default instructions: patches LiteLLM's helper so it stops
    #   prepending the ~5 KB Codex CLI prompt block to every request,
    #   eliminating duplicate instructions and hosted-drift warnings. Operators
    #   can override by setting CHATGPT_DEFAULT_INSTRUCTIONS before startup.
    from cognis.providers.llm.chatgpt_patches import (
        install_chatgpt_responses_cache_passthrough,
        suppress_chatgpt_default_instructions,
    )

    install_chatgpt_responses_cache_passthrough()
    suppress_chatgpt_default_instructions()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        from cognis.core.controller_directory import ControllerInstanceDirectory
        from cognis.core.controller_runtime import ControllerRuntime
        from cognis.core.executor_connection_ownership import ExecutorConnectionOwnership
        from cognis.offline_runtime import preload_bundled_encodings
        from cognis.store.schema import expected_schema_heads

        # Parse bundled tokenizer data once, off request paths. Missing data
        # degrades token counting to logged estimates; it never downloads.
        await asyncio.to_thread(preload_bundled_encodings)
        controller_runtime = ControllerRuntime(config.controller_id)
        app.state.controller_runtime = controller_runtime
        app.state.expected_schema_heads = expected_schema_heads()
        password_hasher = create_password_hasher()
        config_runtime, engine, session_factory, setup_token_manager = await bootstrap_runtime(
            config, password_hasher
        )
        controller_directory = ControllerInstanceDirectory(
            session_factory,
            controller_runtime,
            internal_url=config_runtime.controller_internal_url or None,
        )
        app.state.controller_directory = controller_directory
        executor_connection_ownership = ExecutorConnectionOwnership(
            session_factory,
            controller_runtime.owner_id,
        )
        app.state.executor_connection_ownership = executor_connection_ownership
        auth_provider = JWTAuthProvider(
            config_runtime.jwt_private_key_path, config_runtime.jwt_public_key_path
        )
        if config_runtime.inference_credential_dir is not None:
            from cognis.providers.auth.inference_credentials import provision_companion_tokens

            await provision_companion_tokens(
                config_runtime.inference_credential_dir,
                session_factory,
                auth_provider,
            )
        from cognis.mfa import MfaSecretCipher

        mfa_cipher = MfaSecretCipher(config_runtime.secrets_key_path)
        evidence_policy_fingerprint = trusted_evidence_policy_fingerprint(
            key=mfa_cipher.key_material,
            enabled=config_runtime.trusted_evidence_enabled,
            max_attempts=config_runtime.trusted_evidence_max_attempts,
            max_age_seconds=config_runtime.trusted_evidence_max_age_seconds,
            owner_allowlist=config_runtime.trusted_evidence_owner_allowlist,
        )
        redis_service = RedisService(config_runtime.redis_url)
        from cognis.core.usage.runtime import UsageRuntime
        from cognis.core.usage.settings import load_usage_enabled

        async with session_factory() as usage_settings_session:
            usage_enabled = await load_usage_enabled(usage_settings_session)
        usage_runtime = (
            UsageRuntime(session_factory, controller_owner_id=controller_runtime.owner_id)
            if usage_enabled
            else None
        )
        app.state.usage_analytics_enabled = usage_enabled
        app.state.usage_runtime = usage_runtime
        if usage_runtime is not None:
            await usage_runtime.start()
        app.state.usage_service = usage_runtime.service if usage_runtime else None
        app.state.usage_projector = usage_runtime.projector if usage_runtime else None
        app.state.usage_maintenance = usage_runtime.maintenance if usage_runtime else None
        app.state.usage_capture = usage_runtime.capture if usage_runtime else None
        app.state.usage_quota_recorder = usage_runtime.quota if usage_runtime else None
        providers = build_provider_registry(
            config_runtime,
            session_factory,
            auth_provider,
            redis_service=redis_service,
            usage_capture=app.state.usage_capture,
        )
        from cognis.providers.llm.inference_api import InferenceAPIService

        app.state.inference_api = InferenceAPIService(providers.llm, session_factory)
        if usage_runtime is not None:
            await usage_runtime.start_pricing(resolve_model=providers.llm.get_model_info)
            assert usage_runtime.price_publisher is not None
        app.state.usage_price_publisher = usage_runtime.price_publisher if usage_runtime else None
        from cognis.api.routes.usage import create_usage_router
        from cognis.core.usage.query_service import create_usage_query_service

        usage_query_service = (
            await create_usage_query_service(
                session_factory,
                cursor_secret=hmac.digest(
                    mfa_cipher.key_material, b"cognis.usage.cursors.v1", "sha256"
                ),
            )
            if usage_enabled
            else None
        )
        app.state.usage_query_service = usage_query_service
        if usage_query_service is not None:
            app.include_router(create_usage_router(usage_query_service), prefix="/api/v1")
        await providers.executor.websocket.configure_cluster(
            enabled=config_runtime.runtime_mode == "ha",
            session_factory=session_factory,
            controller_directory=controller_directory,
            controller_runtime=controller_runtime,
            auth_provider=auth_provider,
        )
        local_model_catalog = LocalModelCatalog()
        event_bus = EventBus()
        from cognis.core.inbox import InboxService

        inbox_service = InboxService(session_factory, event_bus)
        from cognis.core.executor_pin_notice_dispatch import ExecutorPinNoticeDispatcher

        executor_pin_notice_dispatcher = ExecutorPinNoticeDispatcher(
            session_factory=session_factory,
            guardrails=providers.guardrails,
            event_bus=event_bus,
        )
        providers.executor_pin_notice_dispatcher = (  # type: ignore[attr-defined]
            executor_pin_notice_dispatcher
        )
        remember_queue = RememberRetryQueue(
            providers.memory,
            session_factory=session_factory,
            event_reader=providers.guardrails,
            event_bus=event_bus,
            trusted_evidence_enabled=config_runtime.trusted_evidence_enabled,
            trusted_evidence_owner_allowlist=config_runtime.trusted_evidence_owner_allowlist,
            trusted_evidence_max_attempts=config_runtime.trusted_evidence_max_attempts,
            trusted_evidence_max_age_seconds=config_runtime.trusted_evidence_max_age_seconds,
            trusted_evidence_policy_fingerprint=evidence_policy_fingerprint,
            trusted_evidence_admission_key=mfa_cipher.key_material,
        )
        await remember_queue.start()
        tool_classification_queue = ToolClassificationQueue(
            session_factory=session_factory,
            llm_provider=providers.llm,
        )
        await tool_classification_queue.start()
        await _print_startup_status(config_runtime, providers, ui_build_dir)
        observability_service = ObservabilityService(
            session_factory,
            owner_id=controller_runtime.owner_id,
            lsp_provider=providers.executor,
        )

        async with session_factory() as session:
            from cognis.core.executor_availability import is_executor_type_available
            from cognis.store.queries import count_users, ensure_default_executor, get_setting_value

            allow_in_process = bool(
                await get_setting_value(session, "executors.allow_in_process", True)
            )
            if allow_in_process and is_executor_type_available("in_process"):
                await ensure_default_executor(session)
            await session.commit()

            auth_provider.token_ttl_seconds = _as_int(
                await get_setting_value(session, "security.token_ttl_seconds", 3600), 3600
            )
            app.state.ws_auth_timeout_seconds = _as_int(
                await get_setting_value(session, "security.ws_auth_timeout_seconds", 10), 10
            )
            api_read_requests_per_minute = _as_int(
                await get_setting_value(session, "security.api_read_requests_per_minute", 600), 600
            )
            api_write_requests_per_minute = _as_int(
                await get_setting_value(session, "security.api_write_requests_per_minute", 200), 200
            )
            # Browser workers share one seeded user. E2E mode uses finite
            # runtime-only capacity and never persists weaker local settings.
            api_read_requests_per_minute, api_write_requests_per_minute = _effective_api_limits(
                e2e_mode=config_runtime.e2e_mode,
                read=api_read_requests_per_minute,
                write=api_write_requests_per_minute,
            )
            cache_max_entries = _as_int(
                await get_setting_value(session, "session.cache_max_entries", 200), 200
            )

            if await count_users(session) == 0:
                token = setup_token_manager.issue()
                if config_runtime.serve_ui and ui_build_dir is not None:
                    sys.stdout.write(
                        f"\nNo users found. Complete setup at:\n  {_build_user_facing_url(config_runtime)}/setup?token={token}\nThis link expires in 15 minutes.\n\n"
                    )
                else:
                    sys.stdout.write(
                        "\nNo users found. Web UI setup is unavailable, so create the first admin with:\n"
                        '  cognis admin create-user admin@example.com --name "Admin"\n\n'
                    )
                sys.stdout.flush()

        pause_waiter = PauseWaiter()
        session_lock = SessionLock()
        session_lock_sweeper_task: asyncio.Task[None] | None = None
        optional_snapshot_warming_task: asyncio.Task[None] | None = None
        session_cache = SessionCache(
            providers.guardrails,
            max_entries=cache_max_entries,
            redis_service=redis_service,
        )
        session_manager = SessionManager(
            session_factory,
            providers,
            session_cache,
            event_bus=event_bus,
            session_lock=session_lock,
        )
        context_assembler = await ContextAssembler.from_session_factory(
            session_factory=session_factory,
            memory=providers.memory,
            guardrails=providers.guardrails,
            llm=providers.llm,
            session_cache=session_cache,
            session_manager=session_manager,
        )
        compaction_strategy = await CompactionStrategy.from_session_factory(
            session_factory=session_factory,
            guardrails=providers.guardrails,
            llm=providers.llm,
            session_cache=session_cache,
        )
        providers.compaction_strategy = compaction_strategy  # type: ignore[attr-defined]
        if providers.executor.in_process is not None:
            providers.executor.in_process.compaction_strategy = compaction_strategy
        decision_engine = await DecisionEngine.from_session_factory(
            session_factory=session_factory,
            llm=providers.llm,
        )
        from cognis.core.tool_output_spool import ToolOutputSpool
        from cognis.core.tool_output_store import (
            FilesystemToolOutputBackend,
            S3ToolOutputBackend,
            ToolOutputBackend,
        )

        # Read-only legacy outputs until they expire; see tool_output_store.
        tool_output_backend: ToolOutputBackend
        if config_runtime.tool_output_backend == "s3":
            tool_output_backend = S3ToolOutputBackend(
                endpoint=config_runtime.tool_output_s3_endpoint,
                access_key=config_runtime.tool_output_s3_access_key,
                secret_key=config_runtime.tool_output_s3_secret_key,
                bucket=config_runtime.tool_output_s3_bucket,
                region=config_runtime.tool_output_s3_region,
            )
        else:
            tool_output_backend = FilesystemToolOutputBackend(Path(config_runtime.data_dir))

        tool_output_spool = ToolOutputSpool()
        from cognis.core.tool_output_maintenance import ToolOutputMaintenanceService
        from cognis.store.coordination import DatabaseLeaseStore

        maintenance_leases = DatabaseLeaseStore(session_factory)
        from cognis.core.provider_monitor import ProviderMonitor

        provider_monitor = ProviderMonitor(
            session_factory,
            providers.llm,
            usage_observer=usage_runtime.quota.observe if usage_runtime else None,
            inbox=inbox_service,
            capacity_observer=providers.llm.clear_inference_limits,
        )
        providers.llm.set_reauthorization_observer(provider_monitor.report_reauthorization_required)
        app.state.provider_monitor = provider_monitor

        # Artifact store for images and other binary content
        from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig

        artifact_signing_secret = (
            config_runtime.artifact_signing_secret
            or _ensure_artifact_signing_secret(config_runtime)
        )
        providers.channel_target_ref_secret = artifact_signing_secret
        artifact_store = ArtifactStore(
            ArtifactStoreConfig(
                backend=config_runtime.artifact_backend,
                path=str(config_runtime.artifact_path),
                s3_endpoint=config_runtime.artifact_s3_endpoint,
                s3_access_key=config_runtime.artifact_s3_access_key,
                s3_secret_key=config_runtime.artifact_s3_secret_key,
                s3_bucket=config_runtime.artifact_s3_bucket,
                s3_region=config_runtime.artifact_s3_region,
                max_size_bytes=config_runtime.artifact_max_size_bytes,
                base_url=_build_user_facing_url(config_runtime),
                signing_secret=artifact_signing_secret,
                signed_url_ttl_seconds=config_runtime.artifact_signed_url_ttl_seconds,
                compression=config_runtime.artifact_compression,
            )
        )
        context_assembler.set_artifact_store(artifact_store)
        tool_output_store = ToolOutputStore(
            artifact_store,
            session_factory,
            legacy=tool_output_backend,
            ttl_hours=config_runtime.tool_output_ttl_hours,
            max_size_mb=config_runtime.tool_output_max_size_mb,
        )
        tool_output_maintenance = ToolOutputMaintenanceService(
            tool_output_store, lease_store=maintenance_leases
        )
        from cognis.core.document_watches import DocumentWatches
        from cognis.core.evaluation_runtime import EvaluationRuntime
        from cognis.core.lineage_events import LineageEvents
        from cognis.core.rich_data import RichDataService

        evaluation_runtime = EvaluationRuntime()
        rich_data_service = RichDataService(session_factory, artifact_store, evaluation_runtime)
        lineage_events = LineageEvents(event_bus, controller_runtime.owner_id)
        session_factory.configure(
            info={
                "rich_data_service": rich_data_service,
                "lineage_events": lineage_events,
            }
        )
        app.state.rich_data_service = rich_data_service
        document_watches = DocumentWatches(session_factory, event_bus, artifact_store)
        app.state.document_watches = document_watches
        providers.llm.set_artifact_store(artifact_store)
        from cognis.core.system_skill_assets import store_system_skill_assets

        await store_system_skill_assets(artifact_store)

        from cognis.core.artifact_maintenance import ArtifactMaintenanceService
        from cognis.store.deliverable_chart_migration import (
            DeliverableChartPayloadMigration,
        )
        from cognis.store.queries import get_setting_value

        deliverable_chart_migration = DeliverableChartPayloadMigration(
            session_factory=session_factory,
            artifact_store=artifact_store,
        )
        await deliverable_chart_migration.start()
        from cognis.core.recordings.service import RecordingLimits, RecordingService

        recordings = RecordingService(
            session_factory,
            artifact_store,
            limits=RecordingLimits(
                segment_max_bytes=config.recording_segment_max_size_bytes,
                max_segments=config.recording_max_segments,
            ),
            event_bus=event_bus,
        )
        app.state.recordings = recordings
        artifact_maintenance = ArtifactMaintenanceService(
            session_factory=session_factory,
            artifact_store=artifact_store,
            lease_store=maintenance_leases,
            recordings=recordings,
        )
        await artifact_maintenance.start()
        from cognis.core.storage_inventory import StorageInventoryService

        storage_inventory = StorageInventoryService(
            session_factory=session_factory,
            artifact_store=artifact_store,
            lease_store=maintenance_leases,
        )
        await storage_inventory.start()
        from cognis.core.content_dependencies import RichPurposeChecker
        from cognis.core.content_lifecycle import ContentLifecycleService

        content_lifecycle = ContentLifecycleService(
            session_factory=session_factory,
            artifact_store=artifact_store,
            purpose_checker=RichPurposeChecker(session_factory, artifact_store, rich_data_service),
            lease_store=maintenance_leases,
        )
        app.state.content_lifecycle = content_lifecycle
        await content_lifecycle.start()
        from cognis.core.content_lifecycle_rule_service import ContentLifecycleRuleService

        content_lifecycle_rules = ContentLifecycleRuleService(
            session_factory=session_factory,
            lifecycle=content_lifecycle,
            lease_store=maintenance_leases,
        )
        app.state.content_lifecycle_rules = content_lifecycle_rules
        await content_lifecycle_rules.start()

        from cognis.knowledgebase.indexer import KnowledgebaseIndexer
        from cognis.knowledgebase.service import KnowledgebaseService
        from cognis.knowledgebase.vector import (
            DisabledVectorBackend,
            KnowledgebaseVectorBackend,
            QdrantVectorBackend,
        )

        kb_notes: list[str] = []
        kb_vector_backend: KnowledgebaseVectorBackend
        if config_runtime.knowledgebase_vector_backend == "qdrant":
            kb_vector_backend = QdrantVectorBackend(
                url=config_runtime.knowledgebase_qdrant_url,
                api_key=config_runtime.knowledgebase_qdrant_api_key,
                collection=config_runtime.knowledgebase_qdrant_collection,
                path=config_runtime.knowledgebase_qdrant_path,
            )
        else:
            kb_vector_backend = DisabledVectorBackend()
            kb_notes.append("vector backend disabled")
        kb_backend_health = (
            await kb_vector_backend.health()
            if config_runtime.knowledgebase_vector_backend == "qdrant"
            else {"ok": False}
        )
        kb_backend_unhealthy = config_runtime.knowledgebase_vector_backend == "qdrant" and (
            not kb_backend_health.get("ok", False)
        )
        if kb_backend_unhealthy and config_runtime.knowledgebase_qdrant_path:
            # The operator chose the embedded store, which one process may own;
            # a lock conflict or unusable directory is not a transient outage.
            raise RuntimeError(
                "Embedded Qdrant (COGNIS_KNOWLEDGEBASE_QDRANT_PATH) cannot start: "
                f"{str(kb_backend_health.get('reason', 'unknown')).rstrip('.')}. It supports a single "
                "controller process; multi-replica or multi-worker deployments need "
                "a Qdrant server (COGNIS_KNOWLEDGEBASE_QDRANT_URL)."
            )
        if kb_backend_unhealthy:
            kb_notes.append(
                f"vector backend unhealthy: {kb_backend_health.get('reason', 'unknown')}"
            )
        knowledgebase_backend_enabled = (
            config_runtime.knowledgebase_vector_backend == "qdrant"
            and bool(kb_backend_health.get("ok", False))
        )
        knowledgebase_service = KnowledgebaseService(
            session_factory=session_factory,
            inbox_service=inbox_service,
            artifact_store=artifact_store,
            llm=providers.llm,
            vector_backend=kb_vector_backend,
            enabled=knowledgebase_backend_enabled,
            disabled_notes=kb_notes,
            max_artifact_size_bytes=config_runtime.knowledgebase_max_artifact_size_bytes,
            max_chunks_per_artifact=config_runtime.knowledgebase_max_chunks_per_artifact,
            chunk_target_tokens=config_runtime.knowledgebase_chunk_target_tokens,
            chunk_overlap_tokens=config_runtime.knowledgebase_chunk_overlap_tokens,
        )
        knowledgebase_indexer = KnowledgebaseIndexer(
            session_factory=session_factory,
            artifact_store=artifact_store,
            llm=providers.llm,
            vector_backend=kb_vector_backend,
            enabled=knowledgebase_backend_enabled,
            poll_interval_seconds=config_runtime.knowledgebase_index_poll_interval_seconds,
            max_artifact_size_bytes=config_runtime.knowledgebase_max_artifact_size_bytes,
            max_chunks_per_artifact=config_runtime.knowledgebase_max_chunks_per_artifact,
            chunk_target_tokens=config_runtime.knowledgebase_chunk_target_tokens,
            chunk_overlap_tokens=config_runtime.knowledgebase_chunk_overlap_tokens,
            embedding_batch_size=config_runtime.knowledgebase_embedding_batch_size,
            controller_owner_id=controller_runtime.owner_id,
        )
        await knowledgebase_indexer.start()

        from cognis.core.maintenance_lease import run_periodic_maintenance
        from cognis.core.video import VideoService

        video_service = VideoService(
            session_factory=session_factory,
            artifacts=artifact_store,
            llm=providers.llm,
            usage_maintenance=usage_runtime.maintenance if usage_runtime else None,
        )
        app.state.video_service = video_service
        from cognis.core.audio_jobs import AudioJobService
        from cognis.core.speech import SpeechService

        audio_jobs = AudioJobService(
            SpeechService(
                session_factory=session_factory, artifacts=artifact_store, llm=providers.llm
            )
        )
        app.state.audio_jobs = audio_jobs
        audio_stop = asyncio.Event()
        audio_worker = asyncio.create_task(
            run_periodic_maintenance(
                audio_jobs.tick,
                stop=audio_stop,
                interval_seconds=3,
                resource_key="deliverable-audio-jobs",
                lease_store=maintenance_leases,
            ),
            name="deliverable-audio-jobs",
        )
        from cognis.core.recordings.titles import RecordingTitleService
        from cognis.core.recordings.transcription import RecordingTranscriptionService

        recording_titles = RecordingTitleService(recordings, providers.llm)
        recording_transcriptions = RecordingTranscriptionService(
            recordings,
            providers.llm,
            max_duration_ms=config.recording_max_duration_hours * 3600 * 1000,
            max_total_duration_ms=config.recording_max_total_duration_hours * 3600 * 1000,
            scratch_max_bytes=config.recording_scratch_max_bytes,
            on_transcribed=recording_titles.generate,
        )
        app.state.recording_transcriptions = recording_transcriptions
        recording_transcription_stop = asyncio.Event()
        recording_transcription_worker = asyncio.create_task(
            run_periodic_maintenance(
                recording_transcriptions.tick,
                stop=recording_transcription_stop,
                interval_seconds=3,
                resource_key="recording-transcriptions",
                lease_store=maintenance_leases,
            ),
            name="recording-transcriptions",
        )
        video_stop = asyncio.Event()
        video_worker = asyncio.create_task(
            run_periodic_maintenance(
                video_service.tick,
                stop=video_stop,
                interval_seconds=3,
                resource_key="video-provider-jobs",
                lease_store=maintenance_leases,
            ),
            name="video-provider-jobs",
        )

        from cognis.core.binary_transfers import BinaryTransferService

        binary_transfers = BinaryTransferService(session_factory, artifact_store)
        app.state.binary_transfers = binary_transfers
        binary_transfer_stop = asyncio.Event()
        binary_transfer_worker = asyncio.create_task(
            run_periodic_maintenance(
                binary_transfers.cleanup,
                stop=binary_transfer_stop,
                interval_seconds=60,
                resource_key="binary-transfer-cleanup",
                lease_store=maintenance_leases,
            ),
            name="binary-transfer-cleanup",
        )

        from cognis.core.invariants import UntitledConversationReconciler

        untitled_conversations = UntitledConversationReconciler(
            session_factory, providers.guardrails, event_bus, providers.llm
        )
        untitled_title_stop = asyncio.Event()
        untitled_title_worker = asyncio.create_task(
            run_periodic_maintenance(
                untitled_conversations.reconcile,
                stop=untitled_title_stop,
                interval_seconds=30,
                resource_key="untitled-conversation-titles",
                lease_store=maintenance_leases,
            ),
            name="untitled-conversation-titles",
        )

        tool_router = await ToolRouter.from_session_factory(
            providers.guardrails,
            session_factory,
            llm=providers.llm,
            memory=providers.memory,
            credentials_provider=providers.credentials,
            tool_output_store=tool_output_store,
            image_generation_provider=providers.image_generation,
            artifact_store=artifact_store,
            event_bus=event_bus,
            session_cache=session_cache,
        )
        agent_registry = AgentRegistry(session_factory)
        workflow_registry = WorkflowRegistry(session_factory)
        step_profile_registry = await StepProfileRegistry.from_session_factory(session_factory)
        step_evaluator = await StepEvaluator.from_session_factory(
            session_factory=session_factory,
            llm=providers.llm,
        )
        shared_runtime = await build_shared_runtime(
            providers, knowledgebase_enabled=knowledgebase_backend_enabled
        )
        from cognis.core.project_management import ProjectManagementService

        project_management_service = ProjectManagementService(
            session_factory,
            inbox_service=inbox_service,
            artifact_store=artifact_store,
            workflow_registry=workflow_registry,
        )
        app.state.project_management_service = project_management_service
        from cognis.core.executor_catalog_cache import ExecutorCatalogCache

        executor_catalog_cache = ExecutorCatalogCache(event_bus=event_bus)
        executor_catalog_cache.start()
        if hasattr(providers.executor, "websocket"):
            providers.executor.websocket.register_tool_catalog_changed_callback(
                executor_catalog_cache.executor_catalog_changed
            )
        step_runtime_factory = build_step_runtime_factory(
            executor_catalog_cache=executor_catalog_cache,
            providers=providers,
            shared_registry=shared_runtime.tool_registry,
            shared_connection=shared_runtime.executor_connection,
            session_factory=session_factory,
            project_management_service=project_management_service,
            usage_query_service=usage_query_service,
            artifact_store=artifact_store,
            knowledgebase_service=knowledgebase_service if knowledgebase_backend_enabled else None,
        )
        async with session_factory() as session:
            step_timeout_seconds = await get_setting_value(
                session,
                "session.step_timeout_seconds",
                14400,
            )
            max_tool_calls_per_turn = await get_setting_value(
                session,
                "session.max_tool_calls_per_turn",
                500,
            )
            max_llm_cycles_per_turn = await get_setting_value(
                session,
                "session.max_llm_cycles_per_turn",
                150,
            )
            llm_stream_idle_timeout_seconds = await get_setting_value(
                session,
                "session.llm_stream_idle_timeout_seconds",
                300,
            )
            llm_stream_max_retries = await get_setting_value(
                session,
                "session.llm_stream_max_retries",
                3,
            )
        from cognis.core.hook_runtime import HookRuntime

        hook_runtime = HookRuntime(
            session_factory=session_factory,
            providers=providers,
            session_manager=session_manager,
            session_cache=session_cache,
            event_bus=event_bus,
            lease_store=maintenance_leases,
            workflow_registry=workflow_registry,
            agent_registry=agent_registry,
        )
        app.state.hook_runtime = hook_runtime
        agent_loop = AgentLoop(
            hook_runtime=hook_runtime,
            providers=providers,
            session_manager=session_manager,
            session_cache=session_cache,
            context_assembler=context_assembler,
            compaction_strategy=compaction_strategy,
            tool_router=tool_router,
            remember_queue=remember_queue,
            event_bus=event_bus,
            session_lock=session_lock,
            pause_waiter=pause_waiter,
            session_factory=session_factory,
            tool_classification_queue=tool_classification_queue,
            step_profile_registry=step_profile_registry,
            default_step_timeout_seconds=(
                int(step_timeout_seconds) if isinstance(step_timeout_seconds, int) else 14400
            ),
            default_max_tool_calls_per_turn=(
                int(max_tool_calls_per_turn) if isinstance(max_tool_calls_per_turn, int) else 500
            ),
            default_max_llm_cycles_per_turn=(
                int(max_llm_cycles_per_turn) if isinstance(max_llm_cycles_per_turn, int) else 150
            ),
            default_llm_stream_idle_timeout_seconds=(
                int(llm_stream_idle_timeout_seconds)
                if isinstance(llm_stream_idle_timeout_seconds, int)
                else 300
            ),
            default_llm_stream_max_retries=(
                int(llm_stream_max_retries) if isinstance(llm_stream_max_retries, int) else 3
            ),
            tool_output_store=tool_output_store,
            step_runtime_factory=step_runtime_factory,
            trusted_evidence_enabled=config_runtime.trusted_evidence_enabled,
            trusted_evidence_owner_allowlist=config_runtime.trusted_evidence_owner_allowlist,
            trusted_evidence_policy_fingerprint=evidence_policy_fingerprint,
            trusted_evidence_admission_key=mfa_cipher.key_material,
            trusted_evidence_max_attempts=config_runtime.trusted_evidence_max_attempts,
            trusted_evidence_max_age_seconds=config_runtime.trusted_evidence_max_age_seconds,
        )
        agent_loop.set_controller_recovery(controller_directory, controller_runtime)
        workflow_engine = WorkflowEngine(
            session_factory=session_factory,
            providers=providers,
            agent_loop=agent_loop,
            step_evaluator=step_evaluator,
            workflow_registry=workflow_registry,
            session_manager=session_manager,
            event_bus=event_bus,
            pause_waiter=pause_waiter,
            step_runtime_factory=step_runtime_factory,
            shared_tool_registry=shared_runtime.tool_registry,
            shared_executor_connection=shared_runtime.executor_connection,
            session_cache=session_cache,
        )
        task_queue = await TaskQueue.from_session_factory(
            session_factory=session_factory,
            workflow_engine=workflow_engine,
            workflow_registry=workflow_registry,
            event_bus=event_bus,
            agent_registry=agent_registry,
            websocket_provider=providers.executor.websocket,
            controller_owner_id=controller_runtime.owner_id,
        )
        tool_router._task_queue = task_queue
        agent_loop.set_task_queue(task_queue)
        # Unified notification service — created early so recovery code
        # can use it.  Must be before recover_paused_tasks().
        from cognis.core.notifications import NotificationService
        from cognis.core.web_push import WebPushService, load_web_push_config

        notification_service = NotificationService(
            session_factory=session_factory,
            pause_waiter=pause_waiter,
            event_bus=event_bus,
            providers=providers,
            task_queue=task_queue,
        )

        async def _on_mcp_oauth_completed(
            transaction_id: str,
            *,
            admission_guard: Any | None = None,
            terminal_cleanup: bool = False,
        ) -> None:
            await schedule_mcp_executor_reconfigure_for_app(
                app,
                transaction_id=transaction_id,
                admission_guard=admission_guard,
                terminal_cleanup=terminal_cleanup,
            )

        async def _on_mcp_oauth_token_state_changed(
            user_email: str,
            server_id: str,
            reason: str,
        ) -> None:
            await schedule_mcp_server_executor_reconfigure_for_app(
                app,
                server_id=server_id,
                reason=f"mcp_oauth_{reason}",
            )
            await emit_mcp_oauth_status_changed_for_app(
                app,
                user_email=user_email,
                server_id=server_id,
            )

        mcp_oauth_service = MCPOAuthService(
            session_factory=session_factory,
            key_path=str(config_runtime.secrets_key_path),
            public_base_url=config_runtime.public_base_url,
            notification_service=notification_service,
            on_authorization_completed=_on_mcp_oauth_completed,
            on_token_state_changed=_on_mcp_oauth_token_state_changed,
            executor_provider=providers.executor.websocket
            if hasattr(providers.executor, "websocket")
            else None,
            refresh_timeout_seconds=config_runtime.mcp_oauth_refresh_timeout_seconds,
            controller_owner_id=controller_runtime.owner_id,
        )
        providers.mcp_oauth_service = mcp_oauth_service  # type: ignore[attr-defined]
        tool_router._mcp_oauth_service = mcp_oauth_service  # noqa: SLF001

        async def _reconfigure_managed_mcp_server(server_id: str, reason: str) -> None:
            await schedule_mcp_server_executor_reconfigure_for_app(
                app, server_id=server_id, reason=reason
            )

        tool_router._mcp_reconfigure_server = (  # type: ignore[attr-defined]  # noqa: SLF001
            _reconfigure_managed_mcp_server
        )

        async def _reconfigure_managed_executor(executor_id: str, _reason: str) -> None:
            schedule_executor_reconfigure(app, executor_id)

        tool_router._mcp_reconfigure_executor = (  # type: ignore[attr-defined]  # noqa: SLF001
            _reconfigure_managed_executor
        )
        tool_router._mcp_oauth_status = (  # type: ignore[attr-defined]  # noqa: SLF001
            lambda user_email, server_id: _mcp_oauth_status_payload_for_user(
                app, user_email=user_email, server_id=server_id
            )
        )
        tool_router._mcp_oauth_disconnect = (  # type: ignore[attr-defined]  # noqa: SLF001
            lambda user_email, server_id: disconnect_mcp_oauth_for_user(
                app, user_email=user_email, server_id=server_id
            )
        )
        if hasattr(providers.executor, "websocket"):

            async def _on_mcp_oauth_loopback_callback(
                connection_owner: Any,
                executor_id: str,
                payload: dict[str, Any],
            ) -> None:
                try:
                    await mcp_oauth_service.complete_loopback_callback(
                        connection_owner=connection_owner,
                        executor_id=executor_id,
                        listener_id=str(payload.get("listener_id") or ""),
                        redirect_uri=str(payload.get("redirect_uri") or ""),
                        state=str(payload.get("state") or ""),
                        code=str(payload.get("code") or "") or None,
                        error=str(payload.get("error") or "") or None,
                        error_description=(str(payload.get("error_description") or "") or None),
                    )
                except MCPOAuthError:
                    logger.warning(
                        "mcp oauth: executor loopback callback failed",
                        extra={"extra_data": {"executor_id": executor_id}},
                        exc_info=True,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "mcp oauth: unexpected executor loopback callback failure",
                        extra={"extra_data": {"executor_id": executor_id}},
                    )

            providers.executor.websocket.register_oauth_loopback_callback(
                _on_mcp_oauth_loopback_callback
            )
        tool_router.notification_service = notification_service
        tool_router.pause_waiter = pause_waiter
        agent_loop.notification_service = notification_service
        workflow_engine._notification_service = notification_service  # noqa: SLF001

        web_push_service = WebPushService(
            session_factory=session_factory,
            event_bus=event_bus,
            config=load_web_push_config(config_runtime),
            artifact_store=artifact_store,
        )

        # Reconcile pending notifications from before restart (re-registers
        # PauseWaiters from DB so gates/escalations/step-questions survive).
        await notification_service.reconcile_pending()
        await executor_pin_notice_dispatcher.dispatch_pending()

        async def _executor_pin_notice_worker() -> None:
            while True:
                await asyncio.sleep(60.0)
                try:
                    await executor_pin_notice_dispatcher.dispatch_pending(limit=50)
                except Exception:
                    logger.exception("executor pin notice recovery pass failed")

        executor_pin_notice_worker_task = asyncio.create_task(_executor_pin_notice_worker())
        await mcp_oauth_service.recover_pending_device_authorizations()
        await mcp_oauth_service.recover_terminal_callback_cleanup()

        # TurnScheduler — core-layer turn orchestration, no WebSocket dependency.
        # Must be registered BEFORE task_queue.start() so recovered tasks
        # that complete during startup have a handler for their follow-up.
        from cognis.core.follow_up_currency import FollowUpCurrencyRegistry
        from cognis.core.initial_profile_selection import InitialProfileSelector
        from cognis.core.turn_scheduler import TurnScheduler

        # Features with cancellable follow-up turns (/goal, /loop) register
        # their admission checks here before follow-up recovery runs.
        follow_up_currency = FollowUpCurrencyRegistry()
        turn_scheduler = TurnScheduler(
            follow_up_currency=follow_up_currency,
            initial_profile_selector=InitialProfileSelector(
                session_factory, providers.llm, session_cache
            ),
            session_factory=session_factory,
            workflow_engine=workflow_engine,
            decision_engine=decision_engine,
            task_queue=task_queue,
            session_manager=session_manager,
            session_cache=session_cache,
            redis_service=redis_service,
            compaction_strategy=compaction_strategy,
            agent_loop=agent_loop,
            pause_waiter=pause_waiter,
            notification_service=notification_service,
            providers=providers,
            artifact_store=artifact_store,
            workflow_registry=workflow_registry,
            event_bus=event_bus,
            evidence_append_callback=remember_queue.enqueue_after_user_append,
            tool_output_spool=tool_output_spool,
            controller_runtime=controller_runtime,
            runtime_mode=config_runtime.runtime_mode,
        )
        agent_loop.set_turn_scheduler(turn_scheduler)
        task_queue.set_turn_scheduler(turn_scheduler)

        from cognis.core.tool_backgrounding import ToolBackgroundingService
        from cognis.store.direct_turns import DirectTurnStore

        app.state.tool_backgrounding = ToolBackgroundingService(
            direct_turn_store=(
                DirectTurnStore(session_factory) if controller_runtime is not None else None
            ),
            executor_provider=providers.executor,
        )

        from cognis.channels.managed import ManagedChannelService
        from cognis.core.managed_conversation_maintenance import (
            ManagedConversationMaintenanceService,
        )

        managed_channel_service = ManagedChannelService(
            session_factory,
            turn_scheduler=turn_scheduler,
            notification_service=notification_service,
        )
        providers.managed_channel_service = managed_channel_service
        managed_conversation_maintenance = ManagedConversationMaintenanceService(
            session_factory=session_factory,
            turn_scheduler=turn_scheduler,
            managed_channel_service=managed_channel_service,
        )

        # CommandDispatcher — transport-agnostic slash command handling.
        from cognis.core.commands import CommandDispatcher
        from cognis.core.handoff import HandoffService
        from cognis.core.recap import RecapService

        recap_service = RecapService(
            session_factory=session_factory,
            providers=providers,
            scheduler=turn_scheduler,
            session_cache=session_cache,
            event_bus=event_bus,
            lease_store=maintenance_leases,
        )
        app.state.recap_service = recap_service
        handoff_service = HandoffService(
            agent_loop=agent_loop,
            providers=providers,
            session_cache=session_cache,
            runtime_factory=step_runtime_factory,
            scheduler=turn_scheduler,
            event_bus=event_bus,
        )
        app.state.handoff_service = handoff_service

        from cognis.api.routes.side_threads import after_item_resolver
        from cognis.core.side_thread_deltas import SideThreadDeltaRelay
        from cognis.core.side_threads import SideThreadService

        side_thread_delta_relay = (
            SideThreadDeltaRelay(redis_service=redis_service, event_bus=event_bus)
            if redis_service.configured
            else None
        )
        side_thread_service = SideThreadService(
            session_factory=session_factory,
            session_manager=session_manager,
            providers=providers,
            session_cache=session_cache,
            agent_loop=agent_loop,
            agent_registry=agent_registry,
            lease_store=maintenance_leases,
            event_bus=event_bus,
            after_item_resolver=after_item_resolver(IntarisSessionEventStore(providers.guardrails)),
            delta_relay=side_thread_delta_relay,
        )
        app.state.side_thread_service = side_thread_service

        from cognis.core.conversation_goal import ConversationGoalService
        from cognis.core.followups import FollowUpOriginKind

        goal_service = ConversationGoalService(
            session_factory=session_factory,
            providers=providers,
            scheduler=turn_scheduler,
            session_cache=session_cache,
            event_bus=event_bus,
            step_evaluator=step_evaluator,
        )
        app.state.goal_service = goal_service
        follow_up_currency.register(
            FollowUpOriginKind.CONTINUATION, goal_service.is_follow_up_current
        )

        # Conversation drivers (/loop): timers that start ordinary turns. Started
        # with the other turn-producing services once direct turns are admitted.
        from functools import partial

        from cognis.core.conversation_drivers import (
            ConversationDriverService,
            resolve_conversation_cache_ttl,
        )

        conversation_drivers = ConversationDriverService(
            session_factory=session_factory,
            turn_scheduler=turn_scheduler,
            event_bus=event_bus,
            providers=providers,
            session_cache=session_cache,
            owner_id=controller_runtime.owner_id,
            cache_ttl_resolver=partial(resolve_conversation_cache_ttl, session_factory, providers),
        )
        agent_loop.set_conversation_drivers(conversation_drivers)
        app.state.conversation_drivers = conversation_drivers
        # A loop stopped after its fire was reserved admits no turn for that fire.
        follow_up_currency.register(FollowUpOriginKind.LOOP, conversation_drivers.is_fire_current)

        command_dispatcher = CommandDispatcher(
            session_factory=session_factory,
            session_manager=session_manager,
            session_cache=session_cache,
            compaction_strategy=compaction_strategy,
            providers=providers,
            pause_waiter=pause_waiter,
            notification_service=notification_service,
            turn_scheduler=turn_scheduler,
            recap_service=recap_service,
            handoff_service=handoff_service,
            skill_runtime_factory=step_runtime_factory,
            artifact_store=artifact_store,
            hook_runtime=hook_runtime,
            side_thread_service=side_thread_service,
            goal_service=goal_service,
            conversation_drivers=conversation_drivers,
        )

        from cognis.store.queries import get_setting_value

        async with session_factory() as session:
            session_stale_after_seconds = _as_int(
                await get_setting_value(session, "session.stale_after_seconds", 300),
                300,
            )
            follow_up_recovery_interval_seconds = max(
                1,
                _as_int(
                    await get_setting_value(
                        session, "follow_up_intents.recovery_interval_seconds", 30
                    ),
                    30,
                ),
            )

        recovered_sessions = await session_manager.recover_stale_sessions(
            stale_after_seconds=session_stale_after_seconds
        )
        recovered_tasks = await task_queue.recover_stale_tasks()
        recovered_paused_tasks = await task_queue.recover_paused_tasks()
        recovered_orphaned_step_runs = await task_queue.recover_orphaned_running_step_runs()

        # System-wide invariant reconciliation. Runs after the focused
        # recovery helpers above so any residual drift (e.g. conversations
        # whose active_session_id still points at a terminal session) is
        # cleaned before the drain loop starts picking tasks. The
        # implementation is idempotent and covered by unit tests.
        from cognis.core.invariants import reconcile_invariants

        async with session_factory() as recon_session:
            invariant_reports = await reconcile_invariants(
                recon_session,
                recover_restart_stale_managed_turns=True,
            )
        reconciled_invariant_counts = {
            report.category: report.reconciled_count
            for report in invariant_reports
            if report.reconciled_count
        }
        if reconciled_invariant_counts:
            logger.warning(
                "startup: reconciled invariant violations",
                extra={"extra_data": {"counts": reconciled_invariant_counts}},
            )
        # Drain intents that predate this process before creating handoffs for
        # links interrupted by startup reconciliation. Reversing this order
        # would replay each newly admitted handoff in the same startup pass.
        turn_scheduler.configure_follow_up_recovery(
            interval_seconds=follow_up_recovery_interval_seconds
        )
        recovered_follow_up_intents = await turn_scheduler.recover_follow_up_intents(
            reclaim_processing=True
        )
        recovered_managed_notifications = (
            await turn_scheduler.recover_managed_conversation_notifications()
        )

        logger.info(
            "startup: recovery summary",
            extra={
                "extra_data": {
                    "recovered_sessions": len(recovered_sessions),
                    "recovered_tasks": len(recovered_tasks),
                    "recovered_paused_tasks": len(recovered_paused_tasks),
                    "recovered_orphaned_step_runs": recovered_orphaned_step_runs,
                    "recovered_follow_up_intents": recovered_follow_up_intents,
                    "recovered_managed_notifications": recovered_managed_notifications,
                    "invariant_reports": [report.as_dict() for report in invariant_reports],
                }
            },
        )

        await task_queue.start()

        # Scheduler — evaluates cron/interval/one-shot schedules and
        # creates Tasks via task_queue.submit() when they become due.
        scheduler = Scheduler(
            session_factory=session_factory,
            task_queue=task_queue,
            event_bus=event_bus,
            controller_owner_id=controller_runtime.owner_id,
            notification_service=notification_service,
            precheck_runner=workflow_engine.run_schedule_precheck,
            workflow_registry=workflow_registry,
        )
        await scheduler.start()
        tool_router._scheduler = scheduler
        await turn_scheduler.start_follow_up_recovery(
            interval_seconds=follow_up_recovery_interval_seconds
        )
        await managed_conversation_maintenance.start()

        app.state.config = config_runtime
        app.state.engine = engine
        app.state.session_factory = session_factory
        app.state.storage_stats = StorageStatsService(session_factory)
        content_access = ContentAccessRecorder(session_factory)
        await content_access.start()
        app.state.content_access = content_access
        work_graph_resolver = AuthorizedWorkGraphResolver(session_factory)
        app.state.work_graph_resolver = work_graph_resolver
        app.state.settings_update_lock = asyncio.Lock()
        app.state.setup_token_manager = setup_token_manager
        app.state.password_hasher = password_hasher
        app.state.auth_provider = auth_provider
        app.state.mfa_cipher = mfa_cipher
        app.state.providers = providers
        app.state.local_model_catalog = local_model_catalog
        app.state.login_rate_limiter = LoginRateLimiter()
        app.state.effective_tools_preview_gate = EffectiveToolsPreviewGate()
        app.state.api_rate_limiter = RequestRateLimiter(
            read_requests_per_minute=api_read_requests_per_minute,
            write_requests_per_minute=api_write_requests_per_minute,
        )
        _configure_read_rate_limiters(app)
        app.state.provider_test_results = {}
        app.state.provider_test_cooldowns = {}
        app.state.mfa_cipher = mfa_cipher
        app.state.remember_queue = remember_queue
        app.state.tool_classification_queue = tool_classification_queue
        app.state.artifact_store = artifact_store
        app.state.deliverable_chart_migration = deliverable_chart_migration
        app.state.chat_v2_cursor_secret = f"chat-v2:{artifact_signing_secret}"
        app.state.artifact_maintenance = artifact_maintenance
        app.state.managed_conversation_maintenance = managed_conversation_maintenance
        app.state.knowledgebase_enabled = knowledgebase_backend_enabled
        app.state.knowledgebase_service = knowledgebase_service
        app.state.knowledgebase_indexer = knowledgebase_indexer
        app.state.serve_ui = config_runtime.serve_ui
        app.state.ui_build_dir = str(ui_build_dir) if ui_build_dir is not None else None
        app.state.user_facing_url = _build_user_facing_url(config_runtime)
        app.state.jwt_public_key_fingerprint = _key_fingerprint(config_runtime.jwt_public_key_path)
        app.state.redis_service = redis_service
        app.state.session_cache = session_cache
        app.state.session_manager = session_manager
        app.state.context_assembler = context_assembler
        app.state.compaction_strategy = compaction_strategy
        app.state.decision_engine = decision_engine
        app.state.event_bus = event_bus
        app.state.pause_waiter = pause_waiter
        app.state.session_lock = session_lock
        app.state.tool_router = tool_router
        app.state.agent_registry = agent_registry
        app.state.workflow_registry = workflow_registry
        app.state.step_profile_registry = step_profile_registry
        app.state.step_evaluator = step_evaluator
        app.state.agent_loop = agent_loop
        app.state.workflow_engine = workflow_engine
        app.state.task_queue = task_queue
        app.state.scheduler = scheduler
        app.state.tool_registry = shared_runtime.tool_registry
        app.state.executor_connection = shared_runtime.executor_connection
        # Store as frozensets for O(1) lookup; these are written once at
        # startup and never grow.
        app.state.recovered_session_ids = frozenset(recovered_sessions)
        app.state.recovered_task_ids = frozenset(recovered_tasks)
        app.state.recovered_paused_task_ids = frozenset(recovered_paused_tasks)
        app.state.recovered_orphaned_step_runs = recovered_orphaned_step_runs
        app.state.startup_invariant_reports = [report.as_dict() for report in invariant_reports]

        app.state.notification_service = notification_service
        app.state.inbox_service = inbox_service
        app.state.executor_pin_notice_dispatcher = executor_pin_notice_dispatcher
        app.state.mcp_oauth_service = mcp_oauth_service
        app.state.web_push_service = web_push_service
        app.state.turn_scheduler = turn_scheduler
        video_service.scheduler = turn_scheduler
        app.state.tool_output_store = tool_output_store
        app.state.tool_output_spool = tool_output_spool
        app.state.tool_output_maintenance = tool_output_maintenance
        app.state.command_dispatcher = command_dispatcher

        from cognis.core.background_work_control import (
            BackgroundCommandWorkHandler,
            BackgroundWorkControl,
            GoalWorkHandler,
            ManagedConversationWorkHandler,
            TaskWorkHandler,
        )

        async def _managed_running_turn_id(conversation_id: str) -> str | None:
            # Same running state the Ongoing work projection reports.
            states = await turn_scheduler.durable_running_turn_states([conversation_id])
            state = states.get(conversation_id)
            return str(state.get("turn_id") or "") or None if state else None

        async def _cancel_managed_turn(conversation_id: str, turn_id: str) -> bool:
            return await turn_scheduler.cancel_active_turn(conversation_id, turn_id=turn_id)

        app.state.background_work_control = BackgroundWorkControl(
            session_factory=session_factory,
            handlers={
                "task": TaskWorkHandler(session_factory=session_factory, task_queue=task_queue),
                "managed_conversation": ManagedConversationWorkHandler(
                    session_factory=session_factory,
                    running_turn_id=_managed_running_turn_id,
                    cancel_turn=_cancel_managed_turn,
                ),
                "background_command": BackgroundCommandWorkHandler(
                    executor_provider=providers.executor
                ),
                "goal": GoalWorkHandler(goal_service=goal_service),
            },
        )
        from cognis.core.loop_work_control import LoopWorkHandler

        app.state.background_work_control.register("loop", LoopWorkHandler(conversation_drivers))

        from cognis.api.routes.executors import management_dependencies
        from cognis.api.web_reconfigure import finalize_web_executor_reconfigure_for_app
        from cognis.core.settings_management import SettingsManagement
        from cognis.core.step_profile_management import StepProfileManagement
        from cognis.core.system_management import SystemManagementDependencies
        from cognis.runtime_settings import apply_runtime_setting

        tool_router.system_management = SystemManagementDependencies(
            session_factory=session_factory,
            llm=providers.llm,
            settings=SettingsManagement(
                session_factory=session_factory,
                update_lock=app.state.settings_update_lock,
                apply=lambda key, value: apply_runtime_setting(app, key, value),
                secrets=providers.secrets,
                notify_usage_settings=usage_runtime.notify_settings if usage_runtime else None,
                usage_settings_committed=usage_runtime.wake if usage_runtime else None,
                finalize_web=lambda: finalize_web_executor_reconfigure_for_app(
                    app, reason="web_setting_update"
                ),
            ),
            executors=management_dependencies(app),
            provider_monitor=app.state.provider_monitor,
            provider_test_cooldowns=app.state.provider_test_cooldowns,
            provider_test_results=app.state.provider_test_results,
            step_profiles=StepProfileManagement(session_factory, step_profile_registry),
            usage_price_publisher=app.state.usage_price_publisher,
        )

        ws_manager = WebSocketConnectionManager(app)
        app.state.ws_manager = ws_manager
        from cognis.core.cluster_signals import ClusterEventStoreId, ClusterSignalService

        intaris_event_store = IntarisSessionEventStore(providers.guardrails)
        event_cache_policy = EventCachePolicy(
            ttl_seconds=config_runtime.event_cache_ttl_seconds,
            sliding_expiration=config_runtime.event_cache_sliding_ttl,
            compression_enabled=config_runtime.event_cache_compression_enabled,
            compression_threshold_bytes=config_runtime.event_cache_compression_threshold_bytes,
            redis_value_max_bytes=config_runtime.event_cache_max_value_bytes,
            redis_page_values_enabled=False,
        )
        event_cache_bounds = EventCacheBounds()
        cached_event_store = CachedSessionEventStore(
            intaris_event_store,
            redis_service,
            artifact_signing_secret,
            policy=event_cache_policy,
            bounds=event_cache_bounds,
        )
        shared_chat_snapshot_cache = SharedChatSnapshotCache(
            event_store=cached_event_store,
            redis_service=redis_service,
            policy=event_cache_policy,
            bounds=event_cache_bounds,
            clock=monotonic,
        )
        app.state.intaris_event_store = intaris_event_store
        app.state.cached_event_store = cached_event_store
        from cognis.api.feedback_sources import FeedbackEventSources
        from cognis.core.feedback.agents import FeedbackAgents
        from cognis.core.feedback.primitives import Payloads, Tokens
        from cognis.core.feedback.service import FeedbackService
        from cognis.core.feedback.sources import Sources
        from cognis.core.invariants.feedback import FeedbackReconciler

        feedback_events = FeedbackEventSources(session_factory, cached_event_store)
        feedback_payloads = Payloads(session_factory, artifact_store)
        feedback_sources = Sources(
            session_factory,
            artifact_store,
            Tokens(f"feedback:{artifact_signing_secret}"),
            feedback_events,
        )
        feedback_agents = FeedbackAgents(
            feedback_sources, feedback_payloads, feedback_events.tool_provenance
        )
        feedback = FeedbackService(
            feedback_sources, feedback_payloads, feedback_agents, turn_scheduler, task_queue
        )
        agent_loop.configure_feedback_tools(feedback_agents, sharing=feedback.public)
        tool_router.configure_feedback_tools(feedback_agents, sharing=feedback.public)
        from cognis.tools.builtin.artifact_tools import ContentTools

        tool_router.configure_content_tools(
            ContentTools(
                lifecycle=content_lifecycle,
                storage=app.state.storage_stats,
                rules=content_lifecycle_rules,
            )
        )
        app.state.feedback = feedback
        feedback_reconciler = FeedbackReconciler(feedback)
        app.state.shared_chat_snapshot_cache = shared_chat_snapshot_cache

        cluster_signals = ClusterSignalService(
            database_url=config_runtime.database_url,
            controller_id=controller_runtime.owner_id,
            session_factory=session_factory,
            event_bus=event_bus,
            scope_provider=ws_manager.subscribed_cluster_scopes,
            enabled=config_runtime.runtime_mode == "ha",
            event_store=cached_event_store,
            owner_token_secret=artifact_signing_secret,
            usage_waker=usage_runtime.wake if usage_runtime else None,
            usage_pricing_waker=(
                usage_runtime.price_publisher.wake
                if usage_runtime and usage_runtime.price_publisher
                else None
            ),
        )
        app.state.cluster_signals = cluster_signals
        executor_catalog_cache.attach_catalog_publisher(
            cluster_signals.publish_executor_catalog_change
        )
        from cognis.core.rich_actions import RichActions

        rich_actions = RichActions(
            factory=session_factory,
            store=artifact_store,
            feedback=feedback,
            data=rich_data_service,
            queue=task_queue,
            registry=workflow_registry,
            bus=event_bus,
            cluster=cluster_signals,
        )
        app.state.rich_actions = rich_actions
        await rich_actions.start()
        tool_router.configure_rich_actions(rich_actions)
        from cognis.api.document_chat_transcript import DocumentChatTranscript
        from cognis.core.document_chat import DocumentChat

        document_chat = DocumentChat(
            factory=session_factory,
            store=artifact_store,
            actions=rich_actions,
            data=rich_data_service,
            public=feedback.public,
            scheduler=turn_scheduler,
            transcript=DocumentChatTranscript(session_factory, cached_event_store),
            step_profiles=step_profile_registry,
        )
        agent_loop.configure_document_chat(document_chat)
        app.state.document_chat = document_chat
        notification_service.cluster_signals = cluster_signals
        inbox_service.cluster_signals = cluster_signals
        side_thread_service.cluster_signals = cluster_signals
        task_queue.cluster_signals = cluster_signals
        workflow_engine.cluster_signals = cluster_signals  # type: ignore[attr-defined]
        turn_scheduler.cluster_signals = cluster_signals  # type: ignore[attr-defined]
        executor_pin_notice_dispatcher.cluster_signals = cluster_signals  # type: ignore[attr-defined]

        from cognis.store.work_live_invalidation import register_live_work_waker

        def _publish_live_work_owners(revisions: dict[str, int]) -> None:
            async def publish() -> None:
                for owner_email, revision in revisions.items():
                    await cluster_signals.publish_work_invalidation(
                        scope_key="*",
                        user_email=owner_email,
                        revision=revision,
                    )

            asyncio.create_task(publish(), name="work-live-topology-invalidation")

        unregister_live_work_waker = register_live_work_waker(_publish_live_work_owners)

        async def _publish_event_append_invalidation(session_token: str, revision: int) -> bool:
            return await cluster_signals.publish_event_store_invalidation(
                store_id=ClusterEventStoreId.INTARIS,
                session_token=session_token,
                revision=revision,
            )

        from cognis.api.chat_v2.activity_overview_computation import (
            ActivityOverviewComputationService,
        )
        from cognis.api.chat_v2.background_event_reads import BackgroundEventReadAdmission
        from cognis.api.chat_v2.snapshot_activity import (
            conversation_needs_snapshot_warm,
            iter_active_snapshot_conversation_ids,
        )
        from cognis.api.chat_v2.snapshot_coordinator import (
            admit_background_snapshot_reads,
            load_conversation_snapshot_context,
            warm_chat_snapshot_coordinated,
        )
        from cognis.api.chat_v2.snapshot_metrics import SNAPSHOT_CACHE_METRICS
        from cognis.api.chat_v2.snapshot_warmer import (
            ChatSnapshotActiveReconciler,
            ChatSnapshotWarmer,
            WarmResult,
        )
        from cognis.store.models import Conversation

        # This semaphore is process-local. PostgreSQL leases and fences provide
        # cross-controller write safety.
        background_event_reads = BackgroundEventReadAdmission(max_concurrency=8)
        activity_overview_computation = ActivityOverviewComputationService()
        app.state.activity_overview_computation = activity_overview_computation
        app.state.background_event_read_admission = background_event_reads

        async def _warm_chat_snapshot(conversation_id: str) -> WarmResult:
            if not shared_chat_snapshot_cache.warming_configured:
                return "skipped", None
            if not shared_chat_snapshot_cache.warming_available:
                return "retry", "redis_unavailable"
            async with session_factory() as session:
                conversation = await session.get(Conversation, conversation_id)
            if conversation is None or conversation.status == "deleted":
                return "skipped", "context_missing"
            if not await conversation_needs_snapshot_warm(
                session_factory, shared_chat_snapshot_cache, conversation_id
            ):
                return "skipped", None
            context = await load_conversation_snapshot_context(
                app,
                user_email=conversation.user_email,
                conversation_id=conversation_id,
            )
            context = admit_background_snapshot_reads(context, background_event_reads)
            return await warm_chat_snapshot_coordinated(app, context)

        snapshot_warmer = ChatSnapshotWarmer(
            _warm_chat_snapshot,
            max_pending=event_cache_bounds.generation_max_sessions,
        )
        await snapshot_warmer.start()
        app.state.chat_snapshot_warmer = snapshot_warmer
        app.state.enqueue_chat_snapshot_warm = snapshot_warmer.enqueue

        active_snapshot_reconciler = ChatSnapshotActiveReconciler(
            lambda: iter_active_snapshot_conversation_ids(session_factory),
            snapshot_warmer.enqueue,
            interval_seconds=event_cache_policy.ttl_seconds / 2,
        )

        async def _stop_snapshot_background(*, drain_timeout_seconds: float) -> None:
            await active_snapshot_reconciler.stop()
            await post_projection_callbacks.stop(drain_timeout_seconds=drain_timeout_seconds)

        event_append_invalidation_dispatcher = EventAppendInvalidationDispatcher(
            event_store=cached_event_store,
            publish_invalidation=_publish_event_append_invalidation,
        )
        await event_append_invalidation_dispatcher.start()
        app.state.event_append_invalidation_dispatcher = event_append_invalidation_dispatcher

        from cognis.api.chat_v2.event_store import IntarisSessionEventStore as WorkRepairEventStore
        from cognis.store.queries import get_setting_value

        async with session_factory() as session:
            work_source_preview_lifetime = _as_int(
                await get_setting_value(session, "work.source_preview_max_lifetime_seconds", 0),
                0,
            )

        work_materializer, post_projection_callbacks = _create_work_projection_runtime(
            session_factory=session_factory,
            event_store=WorkRepairEventStore(providers.guardrails),
            tool_definitions=lambda: {
                definition.name: definition
                for definition in shared_runtime.tool_registry.list_tools()
            },
            event_read_admission=background_event_reads,
            cluster_signals=cluster_signals,
            max_pending=event_cache_bounds.generation_max_sessions,
            on_queue_overflow=lambda: SNAPSHOT_CACHE_METRICS.overflow("warmer"),
            source_preview_max_lifetime_seconds=work_source_preview_lifetime,
        )
        await post_projection_callbacks.start()
        work_materializer.start()
        app.state.work_materializer = work_materializer
        from cognis.api.chat_v2.append_listener import EventAppendListenerFastPath

        _handle_event_append = EventAppendListenerFastPath(
            event_store=cached_event_store,
            invalidation_dispatcher=event_append_invalidation_dispatcher,
            work_materializer=work_materializer,
        )

        async def _handle_cluster_chat_change(event: Any) -> None:
            conversation_id = _snapshot_warm_conversation_id(event)
            if conversation_id is not None:
                snapshot_warmer.enqueue(conversation_id)

        async def _handle_durable_activity(event: Any) -> None:
            conversation_id = event.data.get("conversation_id")
            if isinstance(conversation_id, str):
                snapshot_warmer.enqueue(conversation_id)

        event_bus.subscribe(
            EventType.CLUSTER_SCOPE_INVALIDATED,
            _handle_cluster_chat_change,
        )
        for event_type in (
            EventType.TURN_STARTED,
            EventType.TASK_QUEUED,
            EventType.TASK_STARTED,
        ):
            event_bus.subscribe(event_type, _handle_durable_activity)

        intaris_provider = providers.guardrails
        intaris_provider.add_event_append_listener(_handle_event_append)
        app.state.event_append_listener = _handle_event_append

        def _remove_event_append_listener() -> None:
            remove_listener = getattr(
                intaris_provider,
                "remove_event_append_listener",
                None,
            )
            if callable(remove_listener):
                remove_listener(_handle_event_append)

        chat_v2_runtime_relay = (
            ChatV2RuntimeRedisRelay(
                redis_service=redis_service,
                shared_secret=artifact_signing_secret,
                controller_id=controller_runtime.controller_id,
                incarnation_id=controller_runtime.incarnation_id,
                durable_validator=ws_manager.validate_relay_envelope,
                apply_callback=ws_manager.apply_relayed_runtime,
                has_subscriber=ws_manager.has_chat_v2_subscriber,
            )
            if redis_service.configured
            else None
        )
        app.state.chat_v2_runtime_relay = chat_v2_runtime_relay

        local_model_runtime_manager = LocalModelRuntimeManager(
            session_factory,
            providers.executor.websocket,
            controller_runtime.owner_id,
        )
        local_model_reconciler = LocalModelReconciler(
            session_factory,
            local_model_runtime_manager,
        )
        app.state.local_model_runtime_manager = local_model_runtime_manager
        app.state.local_model_reconciler = local_model_reconciler
        await local_model_runtime_manager.start()
        await local_model_reconciler.start()

        # Channel manager — lifecycle orchestration for channel adapters.
        from cognis.channels.bindings import DatabaseManagedChannelBindingLookup
        from cognis.channels.delivery import ChannelDeliveryService
        from cognis.channels.inbound import InboundPipeline
        from cognis.channels.manager import ChannelManager
        from cognis.channels.observed_targets import DatabaseObservedTargetRecorder
        from cognis.channels.pairing import PairingService

        # Use a lazy ref to avoid circular dependency
        _channel_manager_holder: list[ChannelManager | None] = [None]

        def _get_channel_manager() -> ChannelManager | None:
            return _channel_manager_holder[0]

        pairing_service = PairingService(
            session_factory=session_factory,
            channel_manager_ref=_get_channel_manager,
        )
        inbound_pipeline = InboundPipeline(
            session_factory=session_factory,
            turn_scheduler=turn_scheduler,
            llm_provider=providers.llm,
            session_manager=session_manager,
            pairing_service=pairing_service,
            channel_manager_ref=_get_channel_manager,
            command_dispatcher=command_dispatcher,
            notification_service=notification_service,
            credentials_provider=providers.credentials,
            observed_target_recorder=DatabaseObservedTargetRecorder(session_factory),
            managed_channel_service=managed_channel_service,
        )
        channel_manager = ChannelManager(
            session_factory=session_factory,
            inbound_pipeline=inbound_pipeline,
            secrets_provider=providers.secrets,
            artifact_store=artifact_store,
            event_bus=event_bus,
            controller_owner_id=controller_runtime.owner_id,
            ws_provider=providers.executor.websocket
            if hasattr(providers.executor, "websocket")
            else None,
        )
        _channel_manager_holder[0] = channel_manager
        providers.channel_manager_ref = _get_channel_manager  # type: ignore[attr-defined]
        from cognis.channels.recipients import RecipientResolutionService
        from cognis.channels.target_refs import ChannelTargetRefCodec

        providers.recipient_resolution_service = RecipientResolutionService(
            session_factory,
            codec=ChannelTargetRefCodec(providers.channel_target_ref_secret or ""),
            channel_manager_ref=_get_channel_manager,
        )

        channel_delivery = ChannelDeliveryService(
            session_factory=session_factory,
            event_bus=event_bus,
            channel_manager_ref=_get_channel_manager,
            turn_scheduler=turn_scheduler,
            public_base_url=config_runtime.public_base_url,
            cluster_signals=cluster_signals,
        )
        providers.channel_binding_lookup = DatabaseManagedChannelBindingLookup(session_factory)
        channel_delivery.set_recipient_resolution_service(providers.recipient_resolution_service)
        managed_channel_service.set_delivery_service(channel_delivery)
        from cognis.channels.app_contact import AppContactService

        app_contact_service = AppContactService(
            session_factory=session_factory,
            session_manager=session_manager,
            providers=providers,
            event_bus=event_bus,
            managed_channels=managed_channel_service,
            turn_scheduler=turn_scheduler,
            session_cache=session_cache,
            cluster_signals=cluster_signals,
        )
        managed_channel_service.set_participant_notifier(app_contact_service.schedule_change)
        channel_delivery.set_app_contact_service(app_contact_service)
        app.state.app_contact_service = app_contact_service
        turn_scheduler.set_channel_delivery_service(channel_delivery)
        workflow_engine._channel_delivery = channel_delivery  # noqa: SLF001

        app.state.channel_manager = channel_manager
        app.state.channel_delivery = channel_delivery
        app.state.pairing_service = pairing_service

        # Start channel adapters (non-blocking — failures are logged)
        try:
            await channel_manager.start_all()
        except Exception:
            logger.exception("Failed to start channel adapters")

        await channel_delivery.start()

        async def _session_lock_sweeper() -> None:
            interval_seconds = 900.0
            idle_seconds = 900.0
            while True:
                await asyncio.sleep(interval_seconds)
                for session_id in session_lock.stale_unlocked_session_ids(
                    max_idle_seconds=idle_seconds
                ):
                    session_lock.evict(session_id, reason="sweeper")

        session_lock_sweeper_task = asyncio.create_task(_session_lock_sweeper())
        loop_watchdog = EventLoopWatchdog()
        loop_watchdog.start()
        app.state.loop_watchdog = loop_watchdog
        mcp_oauth_service.start_refresh_maintenance()
        await tool_output_maintenance.start()
        await provider_monitor.start()

        await redis_service.start()
        if side_thread_delta_relay is not None:
            await side_thread_delta_relay.start()
        if chat_v2_runtime_relay is not None:
            await chat_v2_runtime_relay.start()
            turn_scheduler.add_global_observer(ws_manager._observer)
        await controller_directory.start()
        await cluster_signals.start()
        try:
            controller_runtime.mark_schema_compatible()
            # Subscribe before recovered or newly claimed turns can run, so no
            # settled turn is missed.
            goal_service.start()
            await turn_scheduler.start_direct_turn_runtime()
            controller_runtime.mark_ready()
            await controller_directory.mark_ready()
            optional_snapshot_warming_task = _schedule_optional_snapshot_warming(
                session_factory,
                snapshot_warmer,
                active_snapshot_reconciler,
            )
        except BaseException:
            await _cancel_optional_snapshot_warming(optional_snapshot_warming_task)
            event_bus.unsubscribe(
                EventType.CLUSTER_SCOPE_INVALIDATED,
                _handle_cluster_chat_change,
            )
            for event_type in (
                EventType.TURN_STARTED,
                EventType.TASK_QUEUED,
                EventType.TASK_STARTED,
            ):
                event_bus.unsubscribe(event_type, _handle_durable_activity)
            await work_materializer.stop(timeout_seconds=0.25)
            await _stop_snapshot_background(drain_timeout_seconds=0.25)
            await snapshot_warmer.stop(drain_timeout_seconds=0.25)
            await activity_overview_computation.stop()
            _remove_event_append_listener()
            await event_append_invalidation_dispatcher.stop(drain_timeout_seconds=0.25)
            unregister_live_work_waker()
            await cluster_signals.stop()
            await controller_directory.stop()
            if chat_v2_runtime_relay is not None:
                turn_scheduler.remove_global_observer(ws_manager._observer)
                await chat_v2_runtime_relay.stop(drain_timeout_seconds=0.25)
            if side_thread_delta_relay is not None:
                await side_thread_delta_relay.stop()
            raise

        async def _begin_early_drain() -> None:
            await _begin_application_drain(
                controller_runtime=controller_runtime,
                turn_scheduler=turn_scheduler,
                controller_directory=controller_directory,
                scheduler=scheduler,
            )

        async def _drain_early_turns(
            drain_timeout_seconds: float,
            cancel_timeout_seconds: float,
        ) -> dict[str, int]:
            drain_result = await _drain_turn_scheduler(
                turn_scheduler,
                drain_timeout_seconds=drain_timeout_seconds,
                cancel_timeout_seconds=cancel_timeout_seconds,
            )
            if drain_result.get("cancellation_abandoned"):
                logger.warning(
                    "shutdown: forced abandonment after cancellation settlement timeout",
                    extra={"extra_data": drain_result},
                )
            else:
                logger.info(
                    "shutdown: direct turn drain finished",
                    extra={"extra_data": drain_result},
                )
            return drain_result

        executor_provider = providers.executor.websocket
        if not isinstance(executor_provider, ExecutorToolDrainer):
            raise TypeError("WebSocket executor provider does not support tool-call drain")

        async def _drain_early_tool_calls(timeout_seconds: float) -> bool:
            settled = await executor_provider.drain_tool_calls(timeout_seconds=timeout_seconds)
            if not settled:
                logger.warning(
                    "shutdown: executor tool drain timed out",
                    extra={"extra_data": {"timeout_seconds": timeout_seconds}},
                )
            return settled

        shutdown_coordinator.configure(
            ShutdownCallbacks(
                begin_drain=_begin_early_drain,
                drain_turns=_drain_early_turns,
                drain_tool_calls=_drain_early_tool_calls,
            ),
            drain_timeout_seconds=config_runtime.shutdown_drain_timeout_seconds,
            cancel_timeout_seconds=config_runtime.shutdown_cancel_timeout_seconds,
        )
        app.state.shutdown_coordinator = shutdown_coordinator
        await observability_service.start()
        app.state.observability_service = observability_service
        recap_service.start()
        hook_runtime.start(scheduler=turn_scheduler, task_queue=task_queue, agent_loop=agent_loop)
        side_thread_service.start()
        feedback_reconciler.start()
        await conversation_drivers.start()
        from cognis.providers.map_tiles import MapTileService

        map_tiles = MapTileService(config_runtime.map_tile_url)
        app.state.map_tiles = map_tiles
        try:
            yield
        finally:
            await map_tiles.close()
            # Loop timers start turns; stop them on every exit. Shutdown only
            # cancels and joins its own tasks, so the stops below still run.
            await conversation_drivers.shutdown()
            # Goal evaluations publish follow-up turns; join them on every exit.
            await goal_service.stop()
            await feedback_reconciler.stop()

        await hook_runtime.stop()
        await side_thread_service.stop()
        await recap_service.stop()
        await shutdown_coordinator.drain()
        await turn_scheduler.stop_direct_turn_runtime()
        event_bus.unsubscribe(
            EventType.CLUSTER_SCOPE_INVALIDATED,
            _handle_cluster_chat_change,
        )
        for event_type in (
            EventType.TURN_STARTED,
            EventType.TASK_QUEUED,
            EventType.TASK_STARTED,
        ):
            event_bus.unsubscribe(event_type, _handle_durable_activity)
        await _cancel_optional_snapshot_warming(optional_snapshot_warming_task)
        await work_materializer.stop(timeout_seconds=2.0)
        await _stop_snapshot_background(drain_timeout_seconds=2.0)
        await snapshot_warmer.stop(drain_timeout_seconds=2.0)
        await activity_overview_computation.stop()
        _remove_event_append_listener()
        await event_append_invalidation_dispatcher.stop(drain_timeout_seconds=2.0)
        if chat_v2_runtime_relay is not None:
            turn_scheduler.remove_global_observer(ws_manager._observer)
            await chat_v2_runtime_relay.stop(drain_timeout_seconds=1.0)
        if side_thread_delta_relay is not None:
            await side_thread_delta_relay.stop()
        loop_watchdog.stop()
        if session_lock_sweeper_task is not None:
            session_lock_sweeper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session_lock_sweeper_task
        executor_pin_notice_worker_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await executor_pin_notice_worker_task
        await local_model_reconciler.stop()
        await local_model_runtime_manager.stop()
        await tool_output_maintenance.stop()
        await provider_monitor.stop()
        await managed_conversation_maintenance.stop()
        await content_access.stop()
        video_stop.set()
        untitled_title_stop.set()
        untitled_title_worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await untitled_title_worker
        binary_transfer_stop.set()
        binary_transfer_worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await binary_transfer_worker
        audio_stop.set()
        audio_worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await audio_worker
        recording_transcription_stop.set()
        recording_transcription_worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await recording_transcription_worker
        video_worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await video_worker
        await knowledgebase_indexer.stop()
        await kb_vector_backend.close()
        await deliverable_chart_migration.stop()
        await artifact_maintenance.stop()
        await storage_inventory.stop()
        await content_lifecycle_rules.stop()
        await content_lifecycle.stop()
        await channel_delivery.stop()
        await app_contact_service.stop()
        await mcp_oauth_service.shutdown()
        await channel_manager.stop_all()
        await task_queue.stop()
        # No turn runs any more; refreshes still unwinding use the LLM provider,
        # Redis and the database closed below.
        await agent_loop.aclose()
        await rich_actions.close()
        await document_watches.close()
        await executor_catalog_cache.close()
        await shared_runtime.cleanup()
        await remember_queue.stop()
        await tool_classification_queue.stop()
        await providers.executor.cleanup()
        await evaluation_runtime.close()
        await rich_data_service.close()
        await lineage_events.close()
        await providers.llm.aclose()
        if usage_runtime is not None:
            await usage_runtime.aclose()
        await cluster_signals.begin_drain()
        await cluster_signals.stop()
        await session_cache.aclose()
        await shared_chat_snapshot_cache.aclose()
        await cached_event_store.aclose()
        await redis_service.aclose()
        await providers.memory.client.aclose()
        await providers.guardrails.client.aclose()
        await local_model_catalog.aclose()
        await observability_service.stop()
        await controller_directory.stop()
        await work_graph_resolver.stop()
        await engine.dispose()
        controller_runtime.mark_stopped()

    @asynccontextmanager
    async def monitored_lifespan(app: FastAPI) -> AsyncIterator[None]:
        from cognis.core.profiling_control import ProfilingControl
        from cognis.core.profiling_owners import ProfilingOwners

        async with lifespan(app):
            control = ProfilingControl(
                app.state.redis_service,
                app.state.controller_directory,
                app.state.controller_runtime.owner_id,
                ProfilingOwners(
                    app.state.session_cache.resource_owner_accounting,
                    {
                        "turn_scheduler": app.state.turn_scheduler.resource_owner_counts,
                        "llm": getattr(app.state.providers.llm, "resource_owner_counts", None),
                    },
                ),
            )
            app.state.profiling_control = control
            await control.start()
            try:
                yield
            finally:
                await control.stop()

    @asynccontextmanager
    async def accounted_lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Also close usage workers when another service aborts startup/shutdown."""
        try:
            async with monitored_lifespan(app):
                yield
        finally:
            # Idempotent; also covers a startup abort after the goal service
            # subscribed (it starts before the direct-turn runtime).
            goal_service = getattr(app.state, "goal_service", None)
            if goal_service is not None:
                await goal_service.stop()
            runtime = getattr(app.state, "usage_runtime", None)
            if runtime is not None:
                await runtime.aclose()

    app = FastAPI(title="Cognis", version=__version__, lifespan=accounted_lifespan)

    # Middleware stack (execution order is bottom-to-top):
    # 1. SPA middleware — serves UI static files for non-API paths
    # 2. Auth middleware — authenticates /api/* routes
    # 3. CORS middleware — handles CORS preflight and headers
    #
    # Compression is innermost on purpose: BaseHTTPMiddleware wrappers (auth)
    # re-emit every body as a stream, which would hide buffered responses
    # from it. UI files are served precompressed by SPAMiddleware.
    from cognis.api.compression import BufferedGZipMiddleware, ConditionalJsonGetMiddleware

    # Conditional GET hashes the uncompressed body, so it sits inside gzip.
    app.add_middleware(ConditionalJsonGetMiddleware)
    app.add_middleware(BufferedGZipMiddleware)
    if config.serve_ui and ui_build_dir is not None:
        app.add_middleware(SPAMiddleware, directory=ui_build_dir)
    from cognis.core.artifact_authoring import UPLOAD_MAX_BYTES as LIBRARY_UPLOAD_MAX_BYTES

    # Inside CORS so cross-origin clients can read the 413. One extra MiB
    # covers multipart framing and form fields; routes check file sizes.
    app.add_middleware(
        UploadBodyLimitMiddleware,
        limits={
            "/api/v1/artifacts/upload": config.attachment_upload_max_size_bytes + 1024 * 1024,
            "/api/v1/library/artifacts/upload": LIBRARY_UPLOAD_MAX_BYTES + 1024 * 1024,
        },
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(
        KnowledgebaseDocumentUploadLimitMiddleware,
        max_body_bytes=(
            min(
                config.knowledgebase_max_artifact_size_bytes * 4,
                100 * 1024 * 1024,
            )
            + 1024 * 1024
        ),
        max_files=25,
        max_parts=52,
    )
    from cognis.api.inference_limits import InferenceBodyLimitMiddleware
    from cognis.api.usage_lifecycle import UsageDeliveryLifecycleMiddleware

    app.add_middleware(InferenceBodyLimitMiddleware)
    app.add_middleware(
        UsageDeliveryLifecycleMiddleware, capture=lambda: getattr(app.state, "usage_capture", None)
    )
    app.add_middleware(AuthenticationMiddleware)
    app.include_router(auth_router)
    app.include_router(profiling_router)
    from cognis.api.routes.hooks import router as hooks_router

    app.include_router(hooks_router)
    from cognis.api.routes.side_threads import router as side_threads_router

    app.include_router(side_threads_router)
    from cognis.api.routes.inference import router as inference_router
    from cognis.api.routes.inference_routes import router as inference_routes_router

    app.include_router(inference_router)
    app.include_router(inference_routes_router)
    app.include_router(system_router)
    app.include_router(artifacts_router)
    from cognis.api.routes.feedback import (
        feedback_error_response,
    )
    from cognis.api.routes.feedback import (
        public_router as feedback_public_router,
    )
    from cognis.api.routes.feedback import (
        router as feedback_router,
    )
    from cognis.core.feedback.primitives import FeedbackError

    app.include_router(feedback_router)
    app.include_router(feedback_public_router)
    app.add_exception_handler(FeedbackError, feedback_error_response)
    from cognis.api.routes.short_links import router as short_links_router

    app.include_router(short_links_router)
    from cognis.api.routes.transfers import router as transfers_router

    app.include_router(transfers_router)
    app.include_router(artifact_documents_router)
    app.include_router(library_router)
    app.include_router(content_lifecycle_rules_router)
    app.include_router(channels_router)
    app.include_router(chat_v2_router)
    app.include_router(work_router)
    if config.e2e_mode:
        app.include_router(chat_v2_e2e_control_router)
    app.include_router(conversations_router)
    app.include_router(credentials_router)
    app.include_router(dashboard_router)
    app.include_router(deliverables_router)
    app.include_router(agents_router)
    app.include_router(images_router)
    app.include_router(user_avatars_router)
    from cognis.api.routes.videos import router as videos_router

    app.include_router(videos_router)
    app.include_router(knowledgebases_router)
    app.include_router(local_models_router)
    app.include_router(sessions_router)
    app.include_router(settings_router)
    app.include_router(tasks_router)
    app.include_router(schedules_router)
    app.include_router(workflows_router)
    app.include_router(secrets_router)
    app.include_router(search_router)
    app.state.palette_admission = PaletteAdmission()
    app.include_router(palette_router)
    app.include_router(tools_router)
    app.include_router(mcp_oauth_router)
    app.include_router(skills_router)
    app.include_router(executors_router)
    app.include_router(escalations_router)
    app.include_router(notifications_router)
    app.include_router(inbox_router)
    app.include_router(app_contacts_router)
    app.include_router(attention_router)
    app.include_router(projects_router)
    app.include_router(push_router)
    app.include_router(tts_router)
    from cognis.api.routes.audio import router as audio_router

    app.include_router(audio_router)
    from cognis.api.routes.recordings import router as recordings_router

    app.include_router(recordings_router)
    app.include_router(stt_router)
    app.include_router(users_router)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and exc.detail.get("code"):
            return error_response(
                exc.status_code,
                str(exc.detail.get("code")),
                str(exc.detail.get("message", "Request failed")),
                details=exc.detail.get("details"),
            )
        return error_response(exc.status_code, "request_error", str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def request_validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        if request.url.path.startswith("/v1/"):
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "Unsupported or invalid inference parameters",
                        "type": "invalid_request_error",
                        "code": "invalid_request",
                    }
                },
            )
        return error_response(
            422,
            "validation_error",
            "Request validation failed",
            details={"errors": exc.errors()},
        )

    from cognis.store.direct_turns import DirectTurnConflictError

    @app.exception_handler(DirectTurnConflictError)
    async def direct_turn_conflict_handler(
        request: Request, exc: DirectTurnConflictError
    ) -> JSONResponse:
        return error_response(
            409,
            "direct_turn_conflict",
            "The turn request conflicts with an existing request.",
        )

    from cognis.core.step_profiles import StepProfileUnavailableError

    @app.exception_handler(StepProfileUnavailableError)
    async def step_profile_unavailable_handler(
        request: Request, exc: StepProfileUnavailableError
    ) -> JSONResponse:
        return error_response(409, exc.code, exc.message, details=exc.details())

    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
        return error_response(400, "validation_error", str(exc))

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        if isinstance(exc, SQLAlchemyTimeoutError):
            engine = getattr(request.app.state, "engine", None)
            logger.exception(
                "Database connection pool exhausted",
                extra={
                    "extra_data": {
                        # The route template: some paths carry bearer link tokens.
                        "path": getattr(request.scope.get("route"), "path", None),
                        **(pool_snapshot(engine) if engine is not None else {}),
                    }
                },
            )
        else:
            logger.exception("Unhandled API exception")
        return error_response(500, "internal_error", "Internal server error")

    @app.websocket("/api/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await handle_websocket(websocket)

    @app.websocket("/api/executor/ws")
    async def executor_websocket_endpoint(websocket: WebSocket) -> None:
        from cognis.api.executor_ws import handle_executor_websocket

        ws_provider = app.state.providers.executor.websocket
        await handle_executor_websocket(
            websocket,
            ws_provider,
            app.state.providers,
            app.state.session_factory,
        )

    @app.websocket("/api/internal/executor-bridge")
    async def controller_executor_bridge(websocket: WebSocket) -> None:
        from cognis.api.controller_ws import handle_controller_executor_websocket

        await handle_controller_executor_websocket(websocket)

    # NOTE: SPA serving moved to SPAMiddleware (added above) which runs
    # before the FastAPI router, avoiding the 404 exception handler
    # intercepting requests meant for the UI.

    return app
