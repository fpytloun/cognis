"""E2E test fixtures — self-contained stack.

Starts the full Cognis + Mnemory + Intaris + mock-llm stack as subprocesses,
seeds a capability-off e2e agent, and provides helpers for scenario injection
and WS event capture.

No dependency on the integration conftest — fully self-contained.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

import httpx
import pytest

from cognis.bootstrap import ensure_data_dir, ensure_jwt_keypair, ensure_secrets_key
from cognis.config import load_config
from tests.e2e.subprocess_env import ServiceProcess, StackResources, isolated_subprocess_env
from tests.e2e.usage_checkpoint.inputs import LaunchInputs, WorkerInputs, declared_launch

E2E_AGENT_ID = "e2e-test-agent"
E2E_PROVIDER_ID = "e2e-mock-llm"
SCENARIOS_DIR = Path(__file__).parent / "scenarios"
_CAPTURE_ROOT = os.environ.get("COGNIS_E2E_CAPTURE_ROOT")
GOLDEN_DIR = (
    Path(_CAPTURE_ROOT).resolve() / "golden" if _CAPTURE_ROOT else Path(__file__).parent / "golden"
)
CANONICAL_CAPTURE_DIR = (
    Path(_CAPTURE_ROOT).resolve() / "canonical"
    if _CAPTURE_ROOT
    else Path(__file__).parents[2] / "ui" / "src" / "lib" / "chat-v2" / "captures"
)
PROJECTION_RESET_LOCK = Lock()


# ---------------------------------------------------------------------------
# Port + process helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_healthy(
    url: str,
    *,
    timeout: float = 120.0,
    interval: float = 1.0,
    headers: dict[str, str] | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{url}/health", timeout=5.0, headers=headers)
            if response.status_code == 200:
                return
            last_error = RuntimeError(f"Health returned HTTP {response.status_code}")
        except httpx.ConnectError as exc:
            last_error = exc
        except Exception as exc:
            last_error = exc
        time.sleep(interval)
    raise RuntimeError(
        f"Service at {url} did not become healthy within {timeout}s"
        + (f": {last_error}" if last_error else "")
    )


def _start_proc(
    command: list[str],
    env: dict[str, str],
    *,
    label: str,
    log_dir: Path,
    inputs: WorkerInputs | None = None,
) -> ServiceProcess:
    if inputs is not None:
        inputs.before_start()
        if label in {"mnemory", "intaris"}:
            tool = next(
                tool for tool in inputs.launch.spec.companions.installed if tool.name == label
            )
            command = [tool.entrypoint.path, *command[2:]]
    base = isolated_subprocess_env(
        os.environ, env, declared=inputs.environment(label) if inputs else None
    )
    log_path = log_dir / f"{label}.log"
    log_handle = open(log_path, "w")  # noqa: SIM115
    # Opt-in compatibility qualification can run an immutable older controller
    # with its own locked workspace while all companion fixtures stay isolated.
    controller_project = (
        os.environ.get("COGNIS_E2E_CONTROLLER_PROJECT") if label == "cognis" else None
    )
    try:
        if (
            inputs is not None
            and controller_project
            and Path(controller_project).resolve() != Path(__file__).resolve().parents[2]
        ):
            raise ValueError("Usage inputs cannot select another controller workspace")
        proc = subprocess.Popen(
            command,
            env=base,
            cwd=controller_project,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    except BaseException:
        log_handle.close()
        raise
    if inputs is not None:
        inputs.register_child(proc)
    return ServiceProcess(proc, log_handle)


def _stop_proc(proc: ServiceProcess, label: str) -> None:
    proc.stop()


def _dump_log(label: str, proc: ServiceProcess, log_dir: Path) -> None:
    log_path = log_dir / f"{label}.log"
    print(f"\n=== {label} (pid={proc.pid}, poll={proc.poll()}) ===")
    if log_path.exists():
        print(log_path.read_text()[-4096:])


# ---------------------------------------------------------------------------
# E2EStack dataclass
# ---------------------------------------------------------------------------


@dataclass
class E2EStack:
    cognis_url: str
    ws_url: str
    mock_llm_url: str
    mnemory_url: str
    intaris_upstream_url: str
    admin_email: str
    admin_password: str
    admin_token: str
    mnemory_health_token: str
    e2e_agent_id: str
    e2e_conversation_id: str | None
    http: httpx.Client
    intaris_process: subprocess.Popen[Any]
    append_proxy: Any = None
    log_dir: Path | None = None

    def admin_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.admin_token}"}

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        headers = {**self.admin_headers(), **kwargs.pop("headers", {})}
        return self.http.post(f"{self.cognis_url}{path}", headers=headers, **kwargs)

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        headers = {**self.admin_headers(), **kwargs.pop("headers", {})}
        return self.http.get(f"{self.cognis_url}{path}", headers=headers, **kwargs)


# ---------------------------------------------------------------------------
# Session-scoped e2e_stack fixture
# ---------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    """Launch identity is separate from the immutable prepare-time declaration."""
    parser.addoption("--usage-input-spec", default=None)
    parser.addoption("--usage-input-sha256", default=None)
    parser.addoption("--usage-input-test-data-dir", default=None)


@pytest.fixture(scope="session")
def usage_launch(request: pytest.FixtureRequest) -> LaunchInputs | None:
    """Reject missing declared inputs before any stack service can start."""
    enabled = os.environ.get("COGNIS_USAGE_CHECKPOINT") == "1"
    controller_project = os.environ.get("COGNIS_E2E_CONTROLLER_PROJECT")
    if (
        enabled
        and controller_project
        and Path(controller_project).resolve() != Path(__file__).resolve().parents[2]
    ):
        raise ValueError("Usage inputs cannot select another controller workspace")
    launch = declared_launch(
        enabled=enabled,
        spec_path=request.config.getoption("--usage-input-spec"),
        spec_sha256=request.config.getoption("--usage-input-sha256"),
    )
    if launch is not None and (
        launch.spec.companions.data_root != "/work/data"
        or launch.spec.companions.cache.path != "/work/data/new-cache"
        or launch.spec.companions.tools.path != "/work/data/tools"
    ):
        raise ValueError(
            "Usage qualification requires fresh /work/data/new-cache and /work/data/tools"
        )
    return launch


@pytest.fixture(scope="session")
def e2e_stack(
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
    usage_launch: LaunchInputs | None,
) -> Iterator[E2EStack]:
    """Start the full e2e stack: Cognis + Mnemory + Intaris + mock-llm."""
    dict(os.environ)
    base_dir = tmp_path_factory.mktemp("e2e")
    inputs = usage_launch.stage(base_dir) if usage_launch is not None else None
    if inputs is not None:
        request.addfinalizer(inputs.close_if_unused)
    resources = StackResources(inputs=inputs)
    request.addfinalizer(resources.close)
    procs = resources.processes
    clients = resources.clients
    log_dir = base_dir / "logs"
    log_dir.mkdir()

    cognis_port = _free_port()
    mnemory_port = _free_port()
    intaris_port = _free_port()
    intaris_metrics_port = _free_port()
    mock_llm_port = _free_port()

    cognis_url = f"http://127.0.0.1:{cognis_port}"
    mnemory_url = f"http://127.0.0.1:{mnemory_port}"
    intaris_url = f"http://127.0.0.1:{intaris_port}"
    from tests.e2e.append_barrier import AppendProxyServer

    if inputs is not None:
        inputs.before_start()
    append_proxy = AppendProxyServer(intaris_url)
    resources.append_proxy = append_proxy
    mock_llm_url = f"http://127.0.0.1:{mock_llm_port}"
    ws_url = f"ws://127.0.0.1:{cognis_port}/api/ws"

    admin_email = "e2e-admin@cognis-test.example.com"
    admin_password = "e2e-test-password-xyz"

    uvx_path = shutil.which("uvx")
    uv_path = shutil.which("uv")
    if uvx_path is None or uv_path is None:
        if inputs is not None:
            raise RuntimeError("Declared usage requires admitted uvx/uv on PATH")
        pytest.skip("uvx/uv not found on PATH")

    # Bootstrap Cognis keys before starting anything
    cognis_dir = base_dir / "cognis"
    cognis_dir.mkdir()
    database_url = os.environ.get(
        "COGNIS_E2E_TEST_DATABASE_URL", f"sqlite+aiosqlite:///{cognis_dir / 'cognis.db'}"
    )
    from dataclasses import replace

    bootstrap_config = replace(
        load_config(),
        data_dir=cognis_dir,
        host="127.0.0.1",
        port=cognis_port,
        mnemory_url=mnemory_url,
        intaris_url=append_proxy.url,
        database_url=database_url,
        jwt_private_key_path=cognis_dir / "keys" / "private.pem",
        jwt_public_key_path=cognis_dir / "keys" / "public.pem",
        secrets_key_path=cognis_dir / "secrets.key",
        log_level="warning",
        log_format="text",
        serve_ui=os.environ.get("COGNIS_E2E_SERVE_UI") == "1",
        cors_origins=["*"],
        artifact_path=cognis_dir / "artifacts",
        vapid_private_key_path=cognis_dir / "keys" / "vapid_private.pem",
        initial_admin_email=admin_email,
        initial_admin_password=admin_password,
    )
    ensure_data_dir(bootstrap_config)
    ensure_jwt_keypair(bootstrap_config)
    ensure_secrets_key(bootstrap_config)
    public_key_path = str(cognis_dir / "keys" / "public.pem")

    try:
        # Start mock-llm
        mock_llm_proc = _start_proc(
            [
                uv_path,
                "run",
                "python",
                "-m",
                "cognis.testing.mock_llm",
                "--port",
                str(mock_llm_port),
                "--host",
                "127.0.0.1",
            ],
            {
                "MOCK_LLM_PORT": str(mock_llm_port),
                "MOCK_LLM_HOST": "127.0.0.1",
                "MOCK_LLM_SCENARIOS_DIR": str(SCENARIOS_DIR),
                "MOCK_LLM_LOG_LEVEL": "warning",
            },
            label="mock-llm",
            log_dir=log_dir,
            inputs=inputs,
        )
        procs.append(("mock-llm", mock_llm_proc))

        # Start Mnemory
        mnemory_dir = base_dir / "mnemory"
        mnemory_dir.mkdir()
        mnemory_proc = _start_proc(
            [uvx_path, "mnemory"],
            {
                "DATA_DIR": str(mnemory_dir),
                "MCP_HOST": "127.0.0.1",
                "MCP_PORT": str(mnemory_port),
                "MNEMORY_JWT_PUBLIC_KEY": public_key_path,
                "LLM_API_KEY": "mock-key",
                "LLM_BASE_URL": f"{mock_llm_url}/v1",
                "EMBED_API_KEY": "mock-key",
                "EMBED_BASE_URL": f"{mock_llm_url}/v1",
                "LOG_LEVEL": "warning",
            },
            label="mnemory",
            log_dir=log_dir,
            inputs=inputs,
        )
        procs.append(("mnemory", mnemory_proc))

        # Start Intaris
        intaris_dir = base_dir / "intaris"
        intaris_dir.mkdir()
        intaris_env = {
            "DATA_DIR": str(intaris_dir),
            "INTARIS_HOST": "127.0.0.1",
            "INTARIS_PORT": str(intaris_port),
            "METRICS_HOST": "127.0.0.1",
            "METRICS_PORT": str(intaris_metrics_port),
            "INTARIS_JWT_PUBLIC_KEY": public_key_path,
            "LLM_API_KEY": "mock-key",
            "LLM_BASE_URL": f"{mock_llm_url}/v1",
            "ANALYSIS_ENABLED": "false",
            "LOG_LEVEL": "warning",
        }
        # Opt-in only: the PTC qualification agent uses Intaris's ordinary
        # fail-closed evaluator, with a named deterministic test model. The
        # existing capability-off E2E agent and other runs keep their defaults.
        policy_model = os.environ.get("COGNIS_E2E_INTARIS_POLICY_MODEL")
        if policy_model:
            intaris_env["LLM_MODEL"] = policy_model
            intaris_env["JUDGE_LLM_MODEL"] = policy_model
        intaris_proc = _start_proc(
            [uvx_path, "intaris"],
            intaris_env,
            label="intaris",
            log_dir=log_dir,
            inputs=inputs,
        )
        procs.append(("intaris", intaris_proc))

        # Wait for mock-llm, mnemory, intaris
        _wait_healthy(mock_llm_url, timeout=30)
        # Mnemory's main-port health is authenticated; other startup health
        # routes are public. Never attach this audience-specific JWT elsewhere.
        from cognis.providers.auth.jwt import JWTAuthProvider

        health_signer = JWTAuthProvider(
            bootstrap_config.jwt_private_key_path,
            bootstrap_config.jwt_public_key_path,
        )
        mnemory_health_token = health_signer.sign_service_jwt(
            subject=admin_email,
            agent_id=E2E_AGENT_ID,
            audience=["mnemory"],
        )
        _wait_healthy(
            mnemory_url,
            timeout=120,
            headers={"Authorization": f"Bearer {mnemory_health_token}"},
        )
        _wait_healthy(intaris_url, timeout=120)
        append_proxy.start()

        # Start Cognis
        controller_command = [uv_path, "run"]
        if policy_model == "ptc-policy-model":
            # The base controller test environment intentionally omits local
            # executor support. This opt-in acceptance process loads the real
            # workspace package; the test agent still separately opts into
            # Python through its executor's program_runtime.host_enabled flag.
            controller_command.extend(
                [
                    "--with-editable",
                    str(Path(__file__).parents[2] / "packages" / "executor"),
                ]
            )
        controller_command.extend(["cognis-controller", "serve"])
        cognis_proc = _start_proc(
            controller_command,
            {
                "COGNIS_DATA_DIR": str(cognis_dir),
                "DATABASE_URL": database_url,
                "COGNIS_HOST": "127.0.0.1",
                "COGNIS_PORT": str(cognis_port),
                "COGNIS_MNEMORY_URL": mnemory_url,
                "COGNIS_INTARIS_URL": append_proxy.url,
                "COGNIS_INITIAL_ADMIN_EMAIL": admin_email,
                "COGNIS_INITIAL_ADMIN_PASSWORD": admin_password,
                "COGNIS_LOG_FORMAT": "text",
                "COGNIS_LOG_LEVEL": "warning",
                "COGNIS_CORS_ORIGINS": "*",
                "COGNIS_E2E_MODE": "true",
                "COGNIS_DEFAULT_MEMORY_BACKEND": "none",
                "COGNIS_DEFAULT_GUARDRAILS_BACKEND": "none",
                "COGNIS_LOCAL_LLM_API_KEY": "mock-key",
            },
            label="cognis",
            log_dir=log_dir,
            inputs=inputs,
        )
        procs.append(("cognis", cognis_proc))

        _wait_healthy(f"{cognis_url}/api", timeout=120)

    except Exception:
        for label, proc in procs:
            _dump_log(label, proc, log_dir)
        raise

    # Login and get admin token
    http = httpx.Client(timeout=30.0)
    clients.append(http)
    login_resp = http.post(
        f"{cognis_url}/api/auth/login",
        json={"email": admin_email, "password": admin_password, "mode": "native"},
    )
    assert login_resp.status_code == 200, f"Login failed: {login_resp.text}"
    admin_token = login_resp.json()["token"]

    # Seed e2e resources
    e2e_conversation_id = _seed_e2e_resources(
        cognis_url,
        admin_token,
        mock_llm_url,
        http,
        admin_email=admin_email,
        log_dir=log_dir,
    )

    stack = E2EStack(
        cognis_url=cognis_url,
        ws_url=ws_url,
        mock_llm_url=mock_llm_url,
        mnemory_url=mnemory_url,
        intaris_upstream_url=intaris_url,
        admin_email=admin_email,
        admin_password=admin_password,
        admin_token=admin_token,
        mnemory_health_token=mnemory_health_token,
        e2e_agent_id=E2E_AGENT_ID,
        e2e_conversation_id=e2e_conversation_id,
        http=http,
        intaris_process=intaris_proc.process,
        append_proxy=append_proxy,
        log_dir=log_dir,
    )

    yield stack


def _seed_e2e_resources(
    cognis_url: str,
    admin_token: str,
    mock_llm_url: str,
    http: httpx.Client,
    *,
    admin_email: str,
    log_dir: Path,
) -> str | None:
    """Seed e2e provider, agent, and a test conversation."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create mock-llm provider
    provider_resp = http.post(
        f"{cognis_url}/api/v1/llm-providers",
        headers=headers,
        json={
            "provider_id": E2E_PROVIDER_ID,
            "display_name": "Mock LLM (e2e)",
            "location": "controller",
            "backend": "litellm",
            "config": {
                "scope": "system",
                "preset": "litellm_proxy",
                "api_base": f"{mock_llm_url}/v1",
                "default_model": "mock-model",
                "models": [
                    {
                        "model_id": "mock-model",
                        "display_name": "Mock LLM",
                        "supports_tools": True,
                        "supports_streaming": True,
                        "context_window": 131072,
                        "max_output_tokens": 8192,
                        "tier": "cheap",
                    }
                ],
                "auth_config": {"mode": "env", "env_var": "COGNIS_LOCAL_LLM_API_KEY"},
            },
        },
    )
    if provider_resp.status_code not in (200, 409):
        raise RuntimeError(f"Failed to create e2e provider: {provider_resp.text}")
    default_resp = http.post(
        f"{cognis_url}/api/v1/llm-providers/{E2E_PROVIDER_ID}/set-default",
        headers=headers,
    )
    assert default_resp.status_code == 200, default_resp.status_code
    assert default_resp.json()["ok"] is True
    provider_read = http.get(
        f"{cognis_url}/api/v1/llm-providers/{E2E_PROVIDER_ID}", headers=headers
    )
    assert provider_read.status_code == 200
    assert provider_read.json()["is_default"] is True
    # The existing fixture intentionally creates an admin-authorized system
    # provider. Health resolves the system default; the agent remains admin-owned.
    from cognis.ownership import SYSTEM_USER_EMAIL

    assert provider_read.json()["owner_email"] == SYSTEM_USER_EMAIL

    # Create an in-process executor for the e2e agent
    E2E_EXECUTOR_ID = "e2e-inprocess-executor"
    executor_resp = http.post(
        f"{cognis_url}/api/v1/executors",
        headers=headers,
        json={
            "executor_id": E2E_EXECUTOR_ID,
            "name": "E2E In-Process Executor",
            "executor_type": "in_process",
            "labels": {"role": "e2e"},
            "enabled_tool_groups": [],
            "enabled_tools": ["bash"],
            "is_default": True,
            "config": {},
        },
    )
    if executor_resp.status_code not in (200, 409):
        # Executor may already exist — try to continue
        pass

    # Use the stack-local memory service for scripted memory tool calls.
    agent_resp = http.post(
        f"{cognis_url}/api/v1/agents",
        headers=headers,
        json={
            "agent_id": E2E_AGENT_ID,
            "name": "E2E Test Agent",
            "display_name": "E2E Test Agent",
            "description": "Deterministic e2e test agent",
            "system_prompt": "You are a deterministic test assistant. Respond concisely.",
            "capabilities": {
                "memory_backend": "mnemory",
                "guardrails_backend": "none",
            },
            "tools": {
                "builtin_tools": ["memory_search", "memory_add", "bash"],
                "tool_groups": [],
            },
            "permissions": {
                "tool_permissions": {"*": "allow"},
                "can_delegate": False,
            },
            "llm_config": {
                "provider_id": E2E_PROVIDER_ID,
                "model": "mock-model",
            },
            "execution": {
                "executor_id": E2E_EXECUTOR_ID,
            },
            "agent_type": "primary",
            "status": "draft",
        },
    )
    if agent_resp.status_code not in (200, 409):
        raise RuntimeError(f"Failed to create e2e agent: {agent_resp.text}")

    # Activate agent
    activation = http.post(f"{cognis_url}/api/v1/agents/{E2E_AGENT_ID}/activate", headers=headers)
    assert activation.status_code == 200, activation.status_code
    agent_read = http.get(f"{cognis_url}/api/v1/agents/{E2E_AGENT_ID}", headers=headers)
    assert agent_read.status_code == 200
    assert agent_read.json()["owner_email"] == admin_email
    assert agent_read.json()["llm_config"]["provider_id"] == E2E_PROVIDER_ID
    assert agent_read.json()["llm_config"]["model"] == "mock-model"
    health = http.get(f"{cognis_url}/api/health", headers=headers)
    assert health.status_code == 200
    diagnostics = http.get(f"{cognis_url}/api/v1/system/diagnostics", headers=headers)
    assert diagnostics.status_code == 200
    # Capture only public readiness flags, not diagnostic credentials/config.
    # Companion/Mnemory readiness is broader than the UI send gate.
    (log_dir / "public-readiness.json").write_text(
        json.dumps(
            {
                "agent_owner_matches": agent_read.json()["owner_email"] == admin_email,
                "provider_is_fixture_system_default": provider_read.json()["owner_email"]
                == SYSTEM_USER_EMAIL,
                "providers": {
                    category: health.json()["providers"][category]["status"]
                    for category in ("llm", "guardrails")
                },
                "readiness": diagnostics.json()["readiness"],
            },
            indent=2,
        )
    )

    for category in ("llm", "guardrails"):
        assert health.json()["providers"][category]["status"] == "healthy", (
            f"Public UI readiness failed: {category}; see public-readiness.json"
        )

    # Create a test conversation
    conv_resp = http.post(
        f"{cognis_url}/api/v1/conversations",
        headers=headers,
        json={
            "agent_id": E2E_AGENT_ID,
            "title": "E2E test conversation",
            "context": {"type": "web", "ref": None, "platform_data": {}, "memory_labels": {}},
        },
    )
    if conv_resp.status_code == 200:
        return conv_resp.json().get("conversation_id")
    return None


# ---------------------------------------------------------------------------
# WS event capture helper
# ---------------------------------------------------------------------------


def capture_ws_events(
    stack: E2EStack,
    conversation_id: str,
    message: str,
    *,
    timeout: float = 90,
    post_completion_window: float = 3.0,
    capture_reconnect_snapshot: bool = True,
    approval_poller: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Send a message via WebSocket and collect all events.

    Captures events until ``message_complete`` (or ``error``), then continues
    for ``post_completion_window`` seconds to collect post-completion events
    (``conversation_state_delta``, ``workflow_step_completed``, etc.).

    When ``capture_reconnect_snapshot`` is True (default), after the turn
    completes the function opens a **new** WS connection and subscribes to
    the conversation.  The server sends a ``conversation_runtime_snapshot``
    on every (re)connect.  This snapshot is appended to the event stream so
    the golden replay can assert that reconnecting after a completed turn
    never re-injects ``streaming:true`` items.

    This is the critical capture that was missing: the reconnect snapshot is
    the exact event that caused the hanging-spinner bug (stale active_thinking
    re-emitted on reconnect with no subsequent message_complete to finalize).
    """
    import websockets.sync.client as wsc

    events: list[dict[str, Any]] = []
    last_seq: int = 0
    active_session_id: str | None = None

    with wsc.connect(stack.ws_url, close_timeout=5, open_timeout=10) as ws:
        ws.send(json.dumps({"type": "auth", "token": stack.admin_token}))
        auth_msg = json.loads(ws.recv(timeout=15))
        assert auth_msg["type"] == "authenticated", f"WS auth failed: {auth_msg}"
        initial = _subscribe_chat_v2(ws, stack, conversation_id, events=events)
        subscription_deadline = time.monotonic() + 15
        while True:
            initial_frame = json.loads(
                ws.recv(timeout=max(0.01, subscription_deadline - time.monotonic()))
            )
            assert initial_frame["type"] != "error", initial_frame
            events.append(initial_frame)
            if (
                initial_frame["type"] == "chat_v2_frame"
                and initial_frame["scope"]["key"] == initial["scope"]["key"]
            ):
                break
            assert time.monotonic() < subscription_deadline, "No subscription frame"
        previous_ids = {item["id"] for item in initial["timeline"]["items"]}
        from uuid import uuid4

        txn = uuid4().hex
        response = stack.http.put(
            f"{stack.cognis_url}/api/v1/chat/v2/conversations/{conversation_id}/messages/{txn}",
            headers=stack.admin_headers(),
            json={"client_message_id": txn, "content": message, "attachments": []},
        )
        assert response.status_code == 202, response.text
        turn_frame_seen = False

        deadline = time.monotonic() + timeout
        message_complete_at: float | None = None

        while time.monotonic() < deadline:
            try:
                # After message_complete, use the post-completion window
                if message_complete_at is not None:
                    remaining = max(
                        0.05, message_complete_at + post_completion_window - time.monotonic()
                    )
                    if remaining <= 0.05:
                        break
                else:
                    remaining = min(0.2, max(0.05, deadline - time.monotonic()))

                raw = ws.recv(timeout=remaining)
                event = json.loads(raw)
                events.append(event)
                if event.get("type") == "chat_v2_frame":
                    turn_frame_seen = True

                # Track the highest seq and active session for the reconnect
                if isinstance(event.get("seq"), int) and event["seq"] > last_seq:
                    last_seq = event["seq"]
                if event.get("type") == "reconnected":
                    active_session_id = event.get("session_id") or active_session_id
                if event.get("type") == "message_complete":
                    active_session_id = event.get("session_id") or active_session_id
                    if event.get("seq"):
                        last_seq = max(last_seq, event["seq"])

                if event.get("type") in ("message_complete", "error"):
                    if message_complete_at is None:
                        message_complete_at = time.monotonic()
                    if event.get("type") == "error":
                        break  # Stop immediately on error
                    # Continue for post_completion_window to capture trailing events

            except TimeoutError:
                if approval_poller is not None:
                    approval_poller()
                if message_complete_at is not None:
                    continue
                response = stack.get(f"/api/v1/chat/v2/conversations/{conversation_id}/snapshot")
                assert response.status_code == 200, response.text
                snapshot = response.json()
                completed = any(
                    item["id"] not in previous_ids
                    and item.get("kind") == "message"
                    and item.get("role") == "assistant"
                    and item.get("stable")
                    for item in snapshot["timeline"]["items"]
                )
                if (
                    turn_frame_seen
                    and completed
                    and not snapshot["runtime"]["has_active_turn"]
                    and not snapshot["state"]["active_turn"]["has_active_turn"]
                ):
                    events.append({"type": "turn_completed", "snapshot": snapshot})
                    message_complete_at = time.monotonic()

    if not capture_reconnect_snapshot or message_complete_at is None:
        return events

    # A fresh connection must deliver the native scoped subscription frame.
    with wsc.connect(stack.ws_url, close_timeout=5, open_timeout=10) as ws2:
        ws2.send(json.dumps({"type": "auth", "token": stack.admin_token}))
        auth2 = json.loads(ws2.recv(timeout=10))
        assert auth2.get("type") == "authenticated", auth2
        reconnect_snapshot = _subscribe_chat_v2(ws2, stack, conversation_id, events=events)
        events.append(
            {
                "type": "reconnect",
                "scope": reconnect_snapshot["scope"],
                "cursor": reconnect_snapshot["cursor"],
            }
        )
        reconnect_deadline = time.monotonic() + 15
        while True:
            event = json.loads(ws2.recv(timeout=max(0.01, reconnect_deadline - time.monotonic())))
            assert event.get("type") != "error", event
            events.append(event)
            if (
                event.get("type") == "chat_v2_frame"
                and event["scope"]["key"] == reconnect_snapshot["scope"]["key"]
            ):
                break
            assert time.monotonic() < reconnect_deadline, "No scoped reconnect frame"

    # Complete the canonical producer sequence with a server-owned reset and
    # recovery snapshot.  Use the first live frame cursor so the response is
    # produced by real range reconciliation rather than fabricated JSON.
    scope = {"kind": "conversation", "conversation_id": conversation_id}
    snapshot_response = stack.get(_scope_snapshot_path(scope))
    if snapshot_response.status_code == 200:
        current_snapshot = snapshot_response.json()
        frame = next(
            (event for event in events if event.get("type") == "chat_v2_frame"),
            None,
        )
        reset_cursor = frame.get("cursor_before") if frame else current_snapshot["cursor"]
        reset_payload, recovery_payload = _capture_reset_recovery(
            stack,
            scope,
            reset_cursor,
            current_snapshot,
        )
        events.append({"type": "sync", **reset_payload})
        events.append({"type": "snapshot", **recovery_payload})
    return events


def _scope_snapshot_path(scope: dict[str, Any]) -> str:
    """Return the native REST snapshot route for a backend-issued scope."""
    if scope["kind"] == "session":
        return f"/api/v1/chat/v2/sessions/{scope['session_id']}/snapshot"
    if scope["kind"] == "task_step":
        return f"/api/v1/chat/v2/task-steps/{scope['step_run_id']}/snapshot"
    return f"/api/v1/chat/v2/conversations/{scope['conversation_id']}/snapshot"


def _assert_reset_recovery_snapshot(
    *,
    pre_reset: dict[str, Any],
    reset: dict[str, Any],
    recovery: dict[str, Any],
) -> None:
    """Require a recovery snapshot to use the reset response's projection."""
    expected = (reset["schema_version"], reset["projection_version"])
    assert (recovery["schema_version"], recovery["projection_version"]) == expected
    assert (pre_reset["schema_version"], pre_reset["projection_version"]) != expected


def _capture_reset_recovery(
    stack: E2EStack,
    scope: dict[str, Any],
    cursor: str,
    pre_reset: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Atomically advance, reset, and fetch a fresh scoped recovery snapshot."""
    with PROJECTION_RESET_LOCK:
        sync_path = _scope_snapshot_path(scope).removesuffix("/snapshot") + "/sync"
        control = stack.post("/api/v1/chat/v2/e2e/projection-generation")
        assert control.status_code == 200, control.text
        expected_projection_version = control.json()["projection_version"]
        reset = stack.get(sync_path, params={"cursor": cursor, "limit": 1})
        assert reset.status_code == 200, reset.text
        reset_payload = reset.json()
        assert reset_payload["reset_required"] is True, reset_payload
        assert reset_payload["projection_version"] == expected_projection_version, reset_payload
        recovery = stack.get(_scope_snapshot_path(scope))
        assert recovery.status_code == 200, recovery.text
        recovery_payload = recovery.json()
        _assert_reset_recovery_snapshot(
            pre_reset=pre_reset,
            reset=reset_payload,
            recovery=recovery_payload,
        )
    return reset_payload, recovery_payload


def _subscribe_chat_v2(
    ws: Any,
    stack: E2EStack,
    conversation_id: str,
    *,
    events: list[dict[str, Any]] | None = None,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Subscribe to a production ChatV2 scope and optionally record its snapshot."""
    snapshot_scope = scope or {
        "kind": "conversation",
        "conversation_id": conversation_id,
    }
    snapshot = stack.get(_scope_snapshot_path(snapshot_scope))
    assert snapshot.status_code == 200, snapshot.text
    payload = snapshot.json()
    if events is not None:
        # The authoritative snapshot must precede every runtime frame.  This
        # is intentionally fetched through the same native scoped route used
        # by ChatV2Store, rather than reconstructed from websocket messages.
        events.append({"type": "snapshot", **payload})
    ws.send(
        json.dumps(
            {
                "type": "chat_v2_subscribe",
                "scope": payload["scope"],
                "cursor": payload["cursor"],
            }
        )
    )
    return payload


def capture_scoped_scope_events(
    stack: E2EStack,
    scope: dict[str, Any],
    *,
    timeout: float = 10,
) -> list[dict[str, Any]]:
    """Capture a live backend-issued session/task-step scope.

    The scope is taken from the linked task/session resources returned by the
    backend.  Both the REST snapshot and websocket subscription use the
    scope's native route and exact cursor.
    """
    import websockets.sync.client as wsc

    def lifecycle_signature(payload: dict[str, Any]) -> tuple[Any, ...]:
        items = payload.get("timeline", {}).get("items", [])
        tools = tuple(
            (
                item.get("id"),
                item.get("status"),
                item.get("result_preview"),
            )
            for item in items
            if item.get("kind") == "tool_call"
        )
        completed_messages = tuple(
            (item.get("id"), item.get("role"), item.get("content"))
            for item in items
            if item.get("kind") == "message" and item.get("stable")
        )
        return payload.get("scope", {}).get("status"), tools, completed_messages

    events: list[dict[str, Any]] = []
    snapshot_response = stack.get(_scope_snapshot_path(scope))
    assert snapshot_response.status_code == 200, snapshot_response.text
    snapshot = snapshot_response.json()
    events.append({"type": "snapshot", **snapshot})
    current_cursor = snapshot["cursor"]
    last_snapshot_cursor = current_cursor
    last_lifecycle_signature = lifecycle_signature(snapshot)
    with wsc.connect(stack.ws_url, close_timeout=5, open_timeout=10) as ws:
        ws.send(json.dumps({"type": "auth", "token": stack.admin_token}))
        auth_msg = json.loads(ws.recv(timeout=15))
        assert auth_msg["type"] == "authenticated", f"WS auth failed: {auth_msg}"
        # This is an actual reconnect request on the native scope, not a
        # synthetic record.  It makes the producer exercise the same
        # reconnect path used by the UI before it records any frames.
        events.append(
            {
                "type": "reconnect",
                "scope": snapshot["scope"],
                "cursor": snapshot["cursor"],
            }
        )
        ws.send(
            json.dumps(
                {
                    "type": "chat_v2_subscribe",
                    "scope": snapshot["scope"],
                    "cursor": snapshot["cursor"],
                }
            )
        )

        deadline = time.monotonic() + timeout
        subscription_frame_seen = False
        while time.monotonic() < deadline:
            try:
                event = json.loads(
                    ws.recv(timeout=min(0.1, max(0.05, deadline - time.monotonic())))
                )
                assert event.get("type") != "error", event
                if event.get("type") == "chat_v2_frame":
                    subscription_frame_seen = True
                if (
                    event.get("type") == "chat_v2_frame"
                    and event.get("cursor_before") != current_cursor
                ):
                    # Sync polling may already have consumed the same durable
                    # events. Do not promote a now-stale realtime duplicate
                    # after the newer cursor; the live client would reject it.
                    continue
                events.append(event)
                if event.get("type") == "chat_v2_frame" and event.get("cursor_after"):
                    current_cursor = event["cursor_after"]
            except TimeoutError:
                if not subscription_frame_seen:
                    continue
                # Capture authoritative lifecycle snapshots while the native
                # subscription remains attached. A snapshot advances the
                # replay boundary atomically, avoiding partial-sync cursors
                # racing ahead of a later full snapshot.
                live_snapshot_response = stack.get(_scope_snapshot_path(scope))
                assert live_snapshot_response.status_code == 200, live_snapshot_response.text
                live_snapshot = live_snapshot_response.json()
                if live_snapshot["cursor"] != last_snapshot_cursor:
                    signature = lifecycle_signature(live_snapshot)
                    if signature != last_lifecycle_signature:
                        events.append({"type": "snapshot", **live_snapshot})
                        last_lifecycle_signature = signature
                    last_snapshot_cursor = live_snapshot["cursor"]
                    current_cursor = live_snapshot["cursor"]

    # Anchor the reset request to a snapshot that is present in the promoted
    # sequence. Lifecycle-signature compaction may have skipped cursor-only
    # snapshots while still advancing ``current_cursor``.
    pre_reset = stack.get(_scope_snapshot_path(scope))
    assert pre_reset.status_code == 200, pre_reset.text
    pre_reset_payload = pre_reset.json()
    last_promoted_snapshot = next(
        event for event in reversed(events) if event.get("type") == "snapshot"
    )
    if pre_reset_payload["cursor"] != last_promoted_snapshot["cursor"]:
        events.append({"type": "snapshot", **pre_reset_payload})
    current_cursor = pre_reset_payload["cursor"]

    # Ask the live scoped endpoint to reconcile an unsupported cursor.  The
    # server owns the reset_required response; the capture never manufactures
    # one after the fact.  A fresh snapshot records the recovery boundary.
    reset_payload, recovery_payload = _capture_reset_recovery(
        stack,
        scope,
        current_cursor,
        pre_reset_payload,
    )
    events.append({"type": "sync", **reset_payload})
    events.append({"type": "snapshot", **recovery_payload})
    return events


# ---------------------------------------------------------------------------
# Scenario injection helpers
# ---------------------------------------------------------------------------


def inject_scenario(mock_llm_url: str, scenario_id: str) -> None:
    """Set the active scenario on the mock-llm server."""
    resp = httpx.post(
        f"{mock_llm_url}/__mock/active",
        json={"id": scenario_id},
        timeout=5.0,
    )
    resp.raise_for_status()


def clear_active_scenario(mock_llm_url: str) -> None:
    """Clear the active scenario override."""
    with contextlib.suppress(Exception):
        httpx.post(
            f"{mock_llm_url}/__mock/active",
            json={"id": None},
            timeout=5.0,
        )


import contextlib  # noqa: E402 (needed after the function definition)
