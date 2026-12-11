"""Environment variable configuration.

Pure config loading — no side effects. All filesystem/DB operations
are in the bootstrap module.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url

from cognis import json_codec as json


def _expand_path(path: str) -> Path:
    """Expand ~ and env vars in a path."""
    return Path(os.path.expandvars(os.path.expanduser(path)))


def _bounded_float_env(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = os.environ.get(name)
    value = default if raw is None else float(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum:g} and {maximum:g}")
    return value


def _bounded_int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    value = default if raw is None else int(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def _trusted_proxy_cidrs(raw: str) -> tuple[str, ...]:
    cidrs = tuple(value.strip() for value in raw.split(",") if value.strip())
    for cidr in cidrs:
        ip_network(cidr, strict=False)
    return cidrs


def mcp_oauth_trusted_destinations() -> dict[tuple[str, int], tuple[str, ...]]:
    """Read the controller-admin-only, exact-origin OAuth destination policy."""
    name = "COGNIS_MCP_OAUTH_TRUSTED_DESTINATIONS"
    raw = os.environ.get(name, "{}")

    def unique_entries(pairs: list[tuple[str, object]]) -> dict[str, object]:
        entries: dict[str, object] = {}
        for key, value in pairs:
            if key in entries:
                raise ValueError
            entries[key] = value
        return entries

    try:
        if len(raw) > 65536:
            raise ValueError
        entries = json.loads(raw, object_pairs_hook=unique_entries)
        if not isinstance(entries, dict):
            raise ValueError
        result: dict[tuple[str, int], tuple[str, ...]] = {}
        for authority, cidrs in entries.items():
            if not isinstance(authority, str):
                raise ValueError
            parsed = urlsplit(f"https://{authority}")
            host, port = parsed.hostname, parsed.port
            if (
                not host
                or port is None
                or not 1 <= port <= 65535
                or authority != f"{host}:{port}"
                or len(host) > 253
                or "." not in host
                or not all(
                    re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                    for label in host.split(".")
                )
            ):
                raise ValueError
            try:
                ip_address(host)
            except ValueError:
                pass
            else:
                raise ValueError
            if not isinstance(cidrs, list) or not cidrs or len(cidrs) > 16:
                raise ValueError
            for cidr in cidrs:
                if not isinstance(cidr, str) or "/" not in cidr:
                    raise ValueError
                network = ip_network(cidr, strict=True)
                # Permit small RFC1918/ULA subnets, never metadata/link-local ranges.
                if isinstance(network, IPv4Network):
                    allowed = network.prefixlen >= 24 and any(
                        network.subnet_of(IPv4Network(parent))
                        for parent in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
                    )
                else:
                    allowed = network.prefixlen >= 120 and network.subnet_of(
                        IPv6Network("fc00::/7")
                    )
                if not allowed:
                    raise ValueError
            result[(host, port)] = tuple(cidrs)
        if len(result) > 64:
            raise ValueError
        return result
    except (ValueError, TypeError) as exc:
        raise ValueError(
            f"{name} must map exact lowercase hostname:port authorities to "
            "nonempty narrow RFC1918/ULA CIDRs (IPv4 /24+, IPv6 /120+)"
        ) from exc


def _trusted_evidence_owner_allowlist(raw: str) -> tuple[str, ...]:
    """Parse the owner-selection list, preserving deterministic order."""
    if not raw.strip():
        return ()
    values = raw.split(",")
    if any(not value.strip() for value in values):
        raise ValueError("COGNIS_TRUSTED_EVIDENCE_OWNER_ALLOWLIST contains an empty entry")
    return tuple(value.strip().lower() for value in values)


@dataclass(frozen=True)
class CognisConfig:
    """Typed configuration loaded from environment variables."""

    # Core
    data_dir: Path
    host: str
    port: int
    runtime_mode: str
    schema_mode: str
    controller_id: str
    controller_internal_url: str
    shutdown_drain_timeout_seconds: float
    shutdown_cancel_timeout_seconds: float

    # Service URLs
    mnemory_url: str
    intaris_url: str
    public_mnemory_ui_url: str
    public_intaris_ui_url: str
    public_base_url: str

    # Database
    database_url: str

    # Keys
    jwt_private_key_path: Path
    jwt_public_key_path: Path
    secrets_key_path: Path

    # Logging
    log_level: str
    log_format: str

    # UI serving
    serve_ui: bool

    # CORS
    cors_origins: list[str]
    trusted_proxy_cidrs: tuple[str, ...]

    # Browser session cookies
    browser_session_ttl_seconds: int
    session_cookie_domain: str
    session_cookie_samesite: str

    # LSP diagnostics
    lsp_enabled: bool
    lsp_auto_install: bool
    lsp_diagnostics_timeout_ms: int
    lsp_idle_timeout_seconds: int
    lsp_max_concurrent_servers: int

    # Artifact store
    artifact_backend: str
    artifact_path: Path
    artifact_s3_endpoint: str
    artifact_s3_access_key: str
    artifact_s3_secret_key: str
    artifact_s3_bucket: str
    artifact_s3_region: str
    artifact_max_size_bytes: int
    artifact_signed_url_ttl_seconds: int
    artifact_signing_secret: str
    deliverable_share_link_ttl_seconds: int

    # Knowledgebase (optional)
    knowledgebase_vector_backend: str
    knowledgebase_qdrant_url: str
    knowledgebase_qdrant_api_key: str
    knowledgebase_qdrant_path: str
    knowledgebase_qdrant_collection: str
    knowledgebase_index_poll_interval_seconds: float
    knowledgebase_max_artifact_size_bytes: int
    knowledgebase_max_chunks_per_artifact: int
    knowledgebase_chunk_target_tokens: int
    knowledgebase_chunk_overlap_tokens: int
    knowledgebase_embedding_batch_size: int

    # Production crypto
    require_external_crypto: bool

    # Web Push (VAPID)
    vapid_private_key: str
    vapid_public_key: str
    vapid_private_key_path: Path
    vapid_subject: str

    # Redis (session cache L2)
    redis_url: str

    # Tool output storage
    tool_output_backend: str
    tool_output_s3_endpoint: str
    tool_output_s3_access_key: str
    tool_output_s3_secret_key: str
    tool_output_s3_bucket: str
    tool_output_s3_region: str
    tool_output_ttl_hours: int
    tool_output_max_size_mb: int

    # Initial admin (container/CI bootstrap)
    initial_admin_email: str | None
    initial_admin_password: str | None

    # Default backend selection (overridden per-agent via AgentCapabilities)
    default_memory_backend: str
    default_guardrails_backend: str

    # Controller-owned MCP OAuth lifecycle
    mcp_oauth_refresh_timeout_seconds: float
    mcp_oauth_trusted_destinations: dict[tuple[str, int], tuple[str, ...]]

    # Trusted Mnemory evidence rollout and bounded availability
    trusted_evidence_enabled: bool = False
    trusted_evidence_owner_allowlist: tuple[str, ...] = ()
    trusted_evidence_max_attempts: int = 8
    trusted_evidence_max_age_seconds: int = 3600

    # Test-only control-plane routes
    e2e_mode: bool = False
    inference_credential_dir: Path | None = None
    map_tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

    # Canonical Chat v2 event cache
    event_cache_ttl_seconds: int = 60 * 60
    event_cache_sliding_ttl: bool = True
    event_cache_compression_enabled: bool = True
    event_cache_compression_threshold_bytes: int = 64 * 1024
    event_cache_max_value_bytes: int = 2 * 1024 * 1024

    # Largest file accepted by the chat attachment upload route
    attachment_upload_max_size_bytes: int = 200 * 1024 * 1024

    # Storage encoding for new artifact writes ("none" or "zstd"); reads decode both
    artifact_compression: str = "none"

    # Recording limits, independent of the generic artifact size limit
    recording_segment_max_size_bytes: int = 2048 * 1024 * 1024
    recording_max_segments: int = 500
    recording_max_duration_hours: int = 12
    recording_max_total_duration_hours: int = 8
    recording_scratch_max_bytes: int = 2048 * 1024 * 1024


def load_config() -> CognisConfig:
    """Load configuration from environment variables.

    All values have sensible defaults for local development.
    This function is pure — no side effects.
    """
    data_dir = _expand_path(os.environ.get("COGNIS_DATA_DIR", "~/.cognis"))
    runtime_mode = os.environ.get("COGNIS_RUNTIME_MODE", "simple").strip().lower()
    if runtime_mode not in {"simple", "ha"}:
        raise ValueError("COGNIS_RUNTIME_MODE must be 'simple' or 'ha'")
    schema_mode = (
        os.environ.get("COGNIS_SCHEMA_MODE", "validate" if runtime_mode == "ha" else "auto")
        .strip()
        .lower()
    )
    if schema_mode not in {"auto", "validate"}:
        raise ValueError("COGNIS_SCHEMA_MODE must be 'auto' or 'validate'")

    # Derive default database URL from data dir
    default_db_url = f"sqlite+aiosqlite:///{data_dir / 'cognis.db'}"

    cors_raw = os.environ.get("COGNIS_CORS_ORIGINS", "http://localhost:5173")
    cors_origins = [origin.strip() for origin in cors_raw.split(",") if origin.strip()]

    serve_ui_raw = os.environ.get("COGNIS_SERVE_UI", "true").strip().lower()
    serve_ui = serve_ui_raw not in {"0", "false", "no", "off"}
    e2e_mode = os.environ.get("COGNIS_E2E_MODE", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

    lsp_enabled_raw = os.environ.get("COGNIS_LSP_ENABLED", "true").strip().lower()
    lsp_auto_install_raw = os.environ.get("COGNIS_LSP_AUTO_INSTALL", "true").strip().lower()

    mnemory_url = os.environ.get("COGNIS_MNEMORY_URL", "http://localhost:8050").rstrip("/")
    intaris_url = os.environ.get("COGNIS_INTARIS_URL", "http://localhost:8060").rstrip("/")
    public_mnemory_ui_url = os.environ.get("PUBLIC_MNEMORY_UI_URL", mnemory_url).rstrip("/")
    public_intaris_ui_url = os.environ.get("PUBLIC_INTARIS_UI_URL", intaris_url).rstrip("/")

    config = CognisConfig(
        map_tile_url=os.environ.get(
            "COGNIS_MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
        ),
        inference_credential_dir=(
            _expand_path(os.environ["COGNIS_INFERENCE_CREDENTIAL_DIR"])
            if os.environ.get("COGNIS_INFERENCE_CREDENTIAL_DIR")
            else None
        ),
        data_dir=data_dir,
        host=os.environ.get("COGNIS_HOST", "0.0.0.0"),
        port=int(os.environ.get("COGNIS_PORT", "8080")),
        runtime_mode=runtime_mode,
        schema_mode=schema_mode,
        controller_id=os.environ.get("COGNIS_CONTROLLER_ID", "").strip()
        or f"controller-{uuid.uuid4().hex}",
        controller_internal_url=os.environ.get("COGNIS_CONTROLLER_INTERNAL_URL", "")
        .strip()
        .rstrip("/"),
        shutdown_drain_timeout_seconds=_bounded_float_env(
            "COGNIS_SHUTDOWN_DRAIN_TIMEOUT_SECONDS", 30.0, minimum=0.0, maximum=300.0
        ),
        shutdown_cancel_timeout_seconds=_bounded_float_env(
            "COGNIS_SHUTDOWN_CANCEL_TIMEOUT_SECONDS", 10.0, minimum=0.0, maximum=60.0
        ),
        mnemory_url=mnemory_url,
        intaris_url=intaris_url,
        public_mnemory_ui_url=public_mnemory_ui_url,
        public_intaris_ui_url=public_intaris_ui_url,
        public_base_url=os.environ.get("COGNIS_PUBLIC_BASE_URL", "").rstrip("/"),
        database_url=os.environ.get("DATABASE_URL", default_db_url),
        jwt_private_key_path=_expand_path(
            os.environ.get(
                "COGNIS_JWT_PRIVATE_KEY_PATH",
                str(data_dir / "keys" / "private.pem"),
            )
        ),
        jwt_public_key_path=_expand_path(
            os.environ.get(
                "COGNIS_JWT_PUBLIC_KEY_PATH",
                str(data_dir / "keys" / "public.pem"),
            )
        ),
        secrets_key_path=_expand_path(
            os.environ.get(
                "COGNIS_SECRETS_KEY_PATH",
                str(data_dir / "secrets.key"),
            )
        ),
        log_level=os.environ.get("COGNIS_LOG_LEVEL", "info"),
        log_format=os.environ.get("COGNIS_LOG_FORMAT", "json"),
        serve_ui=serve_ui,
        e2e_mode=e2e_mode,
        cors_origins=cors_origins,
        trusted_proxy_cidrs=_trusted_proxy_cidrs(os.environ.get("COGNIS_TRUSTED_PROXY_CIDRS", "")),
        browser_session_ttl_seconds=int(
            os.environ.get("COGNIS_BROWSER_SESSION_TTL_SECONDS", str(30 * 24 * 60 * 60))
        ),
        session_cookie_domain=os.environ.get("COGNIS_SESSION_COOKIE_DOMAIN", "").strip(),
        session_cookie_samesite=os.environ.get("COGNIS_SESSION_COOKIE_SAMESITE", "lax")
        .strip()
        .lower(),
        lsp_enabled=lsp_enabled_raw not in {"0", "false", "no", "off"},
        lsp_auto_install=lsp_auto_install_raw not in {"0", "false", "no", "off"},
        lsp_diagnostics_timeout_ms=int(
            os.environ.get("COGNIS_LSP_DIAGNOSTICS_TIMEOUT_MS", "10000")
        ),
        lsp_idle_timeout_seconds=int(os.environ.get("COGNIS_LSP_IDLE_TIMEOUT_SECONDS", "600")),
        lsp_max_concurrent_servers=int(os.environ.get("COGNIS_LSP_MAX_CONCURRENT_SERVERS", "8")),
        artifact_backend=os.environ.get("COGNIS_ARTIFACT_BACKEND", "filesystem"),
        artifact_path=_expand_path(
            os.environ.get("COGNIS_ARTIFACT_PATH", str(data_dir / "artifacts"))
        ),
        artifact_s3_endpoint=os.environ.get("COGNIS_ARTIFACT_S3_ENDPOINT", "http://localhost:9000"),
        artifact_s3_access_key=os.environ.get("COGNIS_ARTIFACT_S3_ACCESS_KEY", ""),
        artifact_s3_secret_key=os.environ.get("COGNIS_ARTIFACT_S3_SECRET_KEY", ""),
        artifact_s3_bucket=os.environ.get("COGNIS_ARTIFACT_S3_BUCKET", "cognis-artifacts"),
        artifact_s3_region=os.environ.get("COGNIS_ARTIFACT_S3_REGION", ""),
        artifact_max_size_bytes=int(os.environ.get("COGNIS_ARTIFACT_MAX_SIZE_MB", "50"))
        * 1024
        * 1024,
        artifact_signed_url_ttl_seconds=int(
            os.environ.get("COGNIS_ARTIFACT_SIGNED_URL_TTL_SECONDS", "3600")
        ),
        artifact_signing_secret=os.environ.get("COGNIS_ARTIFACT_SIGNING_SECRET", ""),
        artifact_compression=os.environ.get("COGNIS_ARTIFACT_COMPRESSION", "none").strip().lower(),
        deliverable_share_link_ttl_seconds=int(
            os.environ.get("COGNIS_DELIVERABLE_SHARE_LINK_TTL_SECONDS", str(7 * 24 * 60 * 60))
        ),
        knowledgebase_vector_backend=os.environ.get(
            "COGNIS_KNOWLEDGEBASE_VECTOR_BACKEND", "disabled"
        )
        .strip()
        .lower(),
        knowledgebase_qdrant_url=os.environ.get(
            "COGNIS_KNOWLEDGEBASE_QDRANT_URL", "http://localhost:6333"
        ).strip(),
        knowledgebase_qdrant_api_key=os.environ.get(
            "COGNIS_KNOWLEDGEBASE_QDRANT_API_KEY", ""
        ).strip(),
        knowledgebase_qdrant_path=os.environ.get("COGNIS_KNOWLEDGEBASE_QDRANT_PATH", "").strip(),
        knowledgebase_qdrant_collection=os.environ.get(
            "COGNIS_KNOWLEDGEBASE_QDRANT_COLLECTION", "cognis_knowledgebase_chunks"
        ).strip(),
        knowledgebase_index_poll_interval_seconds=float(
            os.environ.get("COGNIS_KNOWLEDGEBASE_INDEX_POLL_INTERVAL_SECONDS", "5")
        ),
        knowledgebase_max_artifact_size_bytes=int(
            os.environ.get("COGNIS_KNOWLEDGEBASE_MAX_ARTIFACT_SIZE_MB", "50")
        )
        * 1024
        * 1024,
        knowledgebase_max_chunks_per_artifact=int(
            os.environ.get("COGNIS_KNOWLEDGEBASE_MAX_CHUNKS_PER_ARTIFACT", "2000")
        ),
        knowledgebase_chunk_target_tokens=int(
            os.environ.get("COGNIS_KNOWLEDGEBASE_CHUNK_TARGET_TOKENS", "800")
        ),
        knowledgebase_chunk_overlap_tokens=int(
            os.environ.get("COGNIS_KNOWLEDGEBASE_CHUNK_OVERLAP_TOKENS", "100")
        ),
        knowledgebase_embedding_batch_size=int(
            os.environ.get("COGNIS_KNOWLEDGEBASE_EMBEDDING_BATCH_SIZE", "32")
        ),
        require_external_crypto=os.environ.get("COGNIS_REQUIRE_EXTERNAL_CRYPTO", "false")
        .strip()
        .lower()
        in {"1", "true", "yes", "on"},
        vapid_private_key=os.environ.get("COGNIS_VAPID_PRIVATE_KEY", "").strip(),
        vapid_public_key=os.environ.get("COGNIS_VAPID_PUBLIC_KEY", "").strip(),
        vapid_private_key_path=_expand_path(
            os.environ.get(
                "COGNIS_VAPID_PRIVATE_KEY_PATH",
                str(data_dir / "keys" / "vapid_private.pem"),
            )
        ),
        vapid_subject=os.environ.get("COGNIS_VAPID_SUBJECT", "mailto:admin@localhost").strip(),
        redis_url=os.environ.get("COGNIS_REDIS_URL", ""),
        event_cache_ttl_seconds=_bounded_int_env(
            "COGNIS_EVENT_CACHE_TTL_SECONDS",
            60 * 60,
            minimum=1,
            maximum=24 * 60 * 60,
        ),
        event_cache_sliding_ttl=_bool_env("COGNIS_EVENT_CACHE_SLIDING_TTL", True),
        event_cache_compression_enabled=_bool_env(
            "COGNIS_EVENT_CACHE_COMPRESSION_ENABLED",
            True,
        ),
        event_cache_compression_threshold_bytes=_bounded_int_env(
            "COGNIS_EVENT_CACHE_COMPRESSION_THRESHOLD_BYTES",
            64 * 1024,
            minimum=1,
            maximum=16 * 1024 * 1024,
        ),
        event_cache_max_value_bytes=_bounded_int_env(
            "COGNIS_EVENT_CACHE_MAX_VALUE_BYTES",
            2 * 1024 * 1024,
            minimum=1,
            maximum=2 * 1024 * 1024,
        ),
        attachment_upload_max_size_bytes=_bounded_int_env(
            "COGNIS_ATTACHMENT_UPLOAD_MAX_SIZE_MB", 200, minimum=1, maximum=10 * 1024
        )
        * 1024
        * 1024,
        recording_segment_max_size_bytes=_bounded_int_env(
            "COGNIS_RECORDING_SEGMENT_MAX_SIZE_MB", 2048, minimum=1, maximum=64 * 1024
        )
        * 1024
        * 1024,
        recording_max_segments=_bounded_int_env(
            "COGNIS_RECORDING_MAX_SEGMENTS", 500, minimum=1, maximum=10_000
        ),
        recording_max_duration_hours=_bounded_int_env(
            "COGNIS_RECORDING_MAX_DURATION_HOURS", 12, minimum=1, maximum=48
        ),
        recording_max_total_duration_hours=_bounded_int_env(
            "COGNIS_RECORDING_MAX_TOTAL_DURATION_HOURS", 8, minimum=1, maximum=48
        ),
        recording_scratch_max_bytes=_bounded_int_env(
            "COGNIS_RECORDING_SCRATCH_MAX_MB", 2048, minimum=64, maximum=64 * 1024
        )
        * 1024
        * 1024,
        tool_output_backend=os.environ.get("COGNIS_TOOL_OUTPUT_BACKEND", "filesystem"),
        tool_output_s3_endpoint=os.environ.get(
            "COGNIS_TOOL_OUTPUT_S3_ENDPOINT", "http://localhost:9000"
        ),
        tool_output_s3_access_key=os.environ.get("COGNIS_TOOL_OUTPUT_S3_ACCESS_KEY", ""),
        tool_output_s3_secret_key=os.environ.get("COGNIS_TOOL_OUTPUT_S3_SECRET_KEY", ""),
        tool_output_s3_bucket=os.environ.get("COGNIS_TOOL_OUTPUT_S3_BUCKET", "cognis-tool-outputs"),
        tool_output_s3_region=os.environ.get("COGNIS_TOOL_OUTPUT_S3_REGION", ""),
        tool_output_ttl_hours=int(os.environ.get("COGNIS_TOOL_OUTPUT_TTL_HOURS", "168")),
        tool_output_max_size_mb=int(os.environ.get("COGNIS_TOOL_OUTPUT_MAX_SIZE_MB", "500")),
        # Compose represents unset optional credentials as empty strings.
        # Preserve nonempty passwords verbatim; only absence disables seeding.
        initial_admin_email=os.environ.get("COGNIS_INITIAL_ADMIN_EMAIL") or None,
        initial_admin_password=os.environ.get("COGNIS_INITIAL_ADMIN_PASSWORD") or None,
        default_memory_backend=os.environ.get("COGNIS_DEFAULT_MEMORY_BACKEND", "mnemory"),
        default_guardrails_backend=os.environ.get("COGNIS_DEFAULT_GUARDRAILS_BACKEND", "intaris"),
        trusted_evidence_enabled=_bool_env("COGNIS_TRUSTED_EVIDENCE_ENABLED", False),
        trusted_evidence_owner_allowlist=_trusted_evidence_owner_allowlist(
            os.environ.get("COGNIS_TRUSTED_EVIDENCE_OWNER_ALLOWLIST", "")
        ),
        trusted_evidence_max_attempts=_bounded_int_env(
            "COGNIS_TRUSTED_EVIDENCE_MAX_ATTEMPTS",
            8,
            minimum=1,
            maximum=100,
        ),
        trusted_evidence_max_age_seconds=_bounded_int_env(
            "COGNIS_TRUSTED_EVIDENCE_MAX_AGE_SECONDS",
            3600,
            minimum=60,
            maximum=7 * 24 * 60 * 60,
        ),
        mcp_oauth_trusted_destinations=mcp_oauth_trusted_destinations(),
        mcp_oauth_refresh_timeout_seconds=_bounded_float_env(
            "COGNIS_MCP_OAUTH_REFRESH_TIMEOUT_SECONDS",
            30.0,
            minimum=5.0,
            maximum=120.0,
        ),
    )
    _validate_config(
        config, controller_id_explicit=bool(os.environ.get("COGNIS_CONTROLLER_ID", "").strip())
    )
    return config


def _validate_config(config: CognisConfig, *, controller_id_explicit: bool) -> None:
    if config.controller_internal_url:
        parsed = urlsplit(config.controller_internal_url)
        try:
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise ValueError(
                "COGNIS_CONTROLLER_INTERNAL_URL must be an absolute HTTP(S) origin"
            ) from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or hostname is None
            or not _valid_origin_hostname(hostname)
            or port == 0
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("COGNIS_CONTROLLER_INTERNAL_URL must be an absolute HTTP(S) origin")
    if config.runtime_mode != "ha":
        return
    errors: list[str] = []
    database_driver = make_url(config.database_url).drivername
    if database_driver != "postgresql+asyncpg":
        errors.append("DATABASE_URL must use PostgreSQL with the asyncpg driver")
    if config.schema_mode != "validate":
        errors.append("COGNIS_SCHEMA_MODE must be 'validate'")
    if config.artifact_backend != "s3":
        errors.append("COGNIS_ARTIFACT_BACKEND must be 's3'")
    if config.tool_output_backend != "s3":
        errors.append("COGNIS_TOOL_OUTPUT_BACKEND must be 's3'")
    if not config.require_external_crypto:
        errors.append("COGNIS_REQUIRE_EXTERNAL_CRYPTO must be enabled")
    if not config.artifact_signing_secret:
        errors.append("COGNIS_ARTIFACT_SIGNING_SECRET must be set")
    if not controller_id_explicit:
        errors.append("COGNIS_CONTROLLER_ID must be set")
    if not config.controller_internal_url:
        errors.append("COGNIS_CONTROLLER_INTERNAL_URL must be set")
    if errors:
        raise ValueError("Invalid HA configuration: " + "; ".join(errors))


def _valid_origin_hostname(hostname: str) -> bool:
    if any(character.isspace() or ord(character) < 32 for character in hostname):
        return False
    try:
        ip_address(hostname)
        return True
    except ValueError:
        pass
    try:
        ascii_hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    if len(ascii_hostname) > 253:
        return False
    labels = ascii_hostname.rstrip(".").split(".")
    return all(
        label
        and len(label) <= 63
        and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label) is not None
        for label in labels
    )


# Environment variable template for `cognis config init`
ENV_TEMPLATE = """\
# Cognis Configuration
# All values shown are defaults. Uncomment and modify as needed.

# Core
# COGNIS_DATA_DIR=~/.cognis
# COGNIS_HOST=0.0.0.0
# COGNIS_PORT=8080
# COGNIS_RUNTIME_MODE=simple
# COGNIS_SCHEMA_MODE=auto
# COGNIS_CONTROLLER_ID=
# COGNIS_CONTROLLER_INTERNAL_URL=
# COGNIS_SHUTDOWN_DRAIN_TIMEOUT_SECONDS=30
# COGNIS_SHUTDOWN_CANCEL_TIMEOUT_SECONDS=10

# Service URLs
# COGNIS_MNEMORY_URL=http://localhost:8050
# COGNIS_INTARIS_URL=http://localhost:8060

# Database (default: SQLite in data dir)
# DATABASE_URL=sqlite+aiosqlite:///~/.cognis/cognis.db
# DATABASE_URL=postgresql+asyncpg://cognis:password@localhost:5432/cognis

# Keys (auto-generated if missing)
# COGNIS_JWT_PRIVATE_KEY_PATH=~/.cognis/keys/private.pem
# COGNIS_JWT_PUBLIC_KEY_PATH=~/.cognis/keys/public.pem
# COGNIS_SECRETS_KEY_PATH=~/.cognis/secrets.key
# COGNIS_REQUIRE_EXTERNAL_CRYPTO=false

# Trusted Mnemory evidence (disabled by default during rollout)
# COGNIS_TRUSTED_EVIDENCE_ENABLED=false
# COGNIS_TRUSTED_EVIDENCE_OWNER_ALLOWLIST=
# COGNIS_TRUSTED_EVIDENCE_MAX_ATTEMPTS=8
# COGNIS_TRUSTED_EVIDENCE_MAX_AGE_SECONDS=3600

# Web Push / PWA notifications (mount from Kubernetes Secret in stateless deployments)
# COGNIS_VAPID_PRIVATE_KEY=
# COGNIS_VAPID_PUBLIC_KEY=
# COGNIS_VAPID_PRIVATE_KEY_PATH=~/.cognis/keys/vapid_private.pem
# Must be a real operator contact URI (RFC 8292), for example mailto:ops@example.com
# or https://example.com/contact. Some push services reject localhost subjects.
# COGNIS_VAPID_SUBJECT=mailto:admin@localhost

# Logging
# COGNIS_LOG_LEVEL=info
# COGNIS_LOG_FORMAT=json

# UI serving
# COGNIS_SERVE_UI=true

# CORS
# COGNIS_CORS_ORIGINS=http://localhost:5173

# Browser session cookies
# COGNIS_BROWSER_SESSION_TTL_SECONDS=2592000
# COGNIS_SESSION_COOKIE_DOMAIN=
# COGNIS_SESSION_COOKIE_SAMESITE=lax

# MCP OAuth refresh (controller-owned, wall-clock bounded)
# COGNIS_MCP_OAUTH_REFRESH_TIMEOUT_SECONDS=30
# COGNIS_MCP_OAUTH_TRUSTED_DESTINATIONS={"oauth-gateway.example.test:443":["10.73.5.19/32"]}

# LSP diagnostics (auto-detect language servers for edit feedback)
# COGNIS_LSP_ENABLED=true
# COGNIS_LSP_AUTO_INSTALL=true
# COGNIS_LSP_DIAGNOSTICS_TIMEOUT_MS=10000
# COGNIS_LSP_IDLE_TIMEOUT_SECONDS=600
# COGNIS_LSP_MAX_CONCURRENT_SERVERS=8

# Artifact store (images, generated content)
# COGNIS_ARTIFACT_BACKEND=filesystem
# COGNIS_ARTIFACT_PATH=~/.cognis/artifacts
# COGNIS_ARTIFACT_S3_ENDPOINT=http://localhost:9000
# COGNIS_ARTIFACT_S3_ACCESS_KEY=
# COGNIS_ARTIFACT_S3_SECRET_KEY=
# COGNIS_ARTIFACT_S3_BUCKET=cognis-artifacts
# COGNIS_ARTIFACT_S3_REGION=
# COGNIS_ARTIFACT_MAX_SIZE_MB=50
# COGNIS_ARTIFACT_SIGNED_URL_TTL_SECONDS=3600
# COGNIS_ARTIFACT_SIGNING_SECRET=
# COGNIS_ARTIFACT_COMPRESSION=none  # "none" or "zstd"; affects new writes only
# COGNIS_DELIVERABLE_SHARE_LINK_TTL_SECONDS=604800

# Recordings
# COGNIS_RECORDING_SEGMENT_MAX_SIZE_MB=2048
# COGNIS_RECORDING_MAX_SEGMENTS=500
# COGNIS_RECORDING_MAX_DURATION_HOURS=12
# COGNIS_RECORDING_MAX_TOTAL_DURATION_HOURS=8
# COGNIS_RECORDING_SCRATCH_MAX_MB=2048

# Knowledgebase (optional; hidden unless backend and embedding route are configured)
# COGNIS_KNOWLEDGEBASE_VECTOR_BACKEND=disabled
# COGNIS_KNOWLEDGEBASE_QDRANT_URL=http://localhost:6333
# COGNIS_KNOWLEDGEBASE_QDRANT_API_KEY=
# COGNIS_KNOWLEDGEBASE_QDRANT_PATH=
# COGNIS_KNOWLEDGEBASE_QDRANT_COLLECTION=cognis_knowledgebase_chunks
# COGNIS_KNOWLEDGEBASE_INDEX_POLL_INTERVAL_SECONDS=5
# COGNIS_KNOWLEDGEBASE_MAX_ARTIFACT_SIZE_MB=50
# COGNIS_KNOWLEDGEBASE_MAX_CHUNKS_PER_ARTIFACT=2000
# COGNIS_KNOWLEDGEBASE_EMBEDDING_BATCH_SIZE=32

# Redis (session cache L2 — empty = L1-only)
# COGNIS_REDIS_URL=redis://localhost:6379/0
# COGNIS_EVENT_CACHE_TTL_SECONDS=3600
# COGNIS_EVENT_CACHE_SLIDING_TTL=true
# COGNIS_EVENT_CACHE_COMPRESSION_ENABLED=true
# COGNIS_EVENT_CACHE_COMPRESSION_THRESHOLD_BYTES=65536
# COGNIS_EVENT_CACHE_MAX_VALUE_BYTES=2097152

# Tool outputs are temporary artifacts kept for TTL_HOURS. The backend, S3 and
# MAX_SIZE_MB settings are deprecated: they configure only the read-only legacy store.
# COGNIS_TOOL_OUTPUT_BACKEND=filesystem
# COGNIS_TOOL_OUTPUT_S3_ENDPOINT=http://localhost:9000
# COGNIS_TOOL_OUTPUT_S3_ACCESS_KEY=
# COGNIS_TOOL_OUTPUT_S3_SECRET_KEY=
# COGNIS_TOOL_OUTPUT_S3_BUCKET=cognis-tool-outputs
# COGNIS_TOOL_OUTPUT_S3_REGION=
# COGNIS_TOOL_OUTPUT_TTL_HOURS=168
# COGNIS_TOOL_OUTPUT_MAX_SIZE_MB=500

# Container/CI: auto-create admin on first start
# COGNIS_INITIAL_ADMIN_EMAIL=admin@example.com
# COGNIS_INITIAL_ADMIN_PASSWORD=changeme
"""
