"""Skill program tools on the executor: dependency environments, helper modules, secrets."""

from __future__ import annotations

import hashlib
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest

from cognis.executor import skill_python
from cognis.executor.program_runtime import ProgramRuntime
from cognis.models.program import (
    ProgramEnvironment,
    ProgramExecutionRequest,
    ProgramLimits,
    ProgramModule,
    ProgramResult,
    ProgramToolCall,
    ProgramToolLookup,
    ProgramToolValue,
)

_OWNER = "owner@example.com"


def _workflow_request(code: str, **fields: Any) -> ProgramExecutionRequest:
    return ProgramExecutionRequest(
        program_id=uuid.uuid4().hex,
        execution_id=uuid.uuid4().hex,
        scope_id=f"skill-tool:{uuid.uuid4().hex}",
        description="Skill tool test:probe",
        code=code,
        mode="workflow",
        program_digest="a" * 64,
        code_digest=hashlib.sha256(code.encode()).hexdigest(),
        tool_manifest_digest="b" * 64,
        limits=ProgramLimits(wall_seconds=60),
        **fields,
    )


def _wheel(tmp_path: Path, name: str = "probe_dependency") -> Path:
    """A local wheel, so installation does not depend on a package index."""
    wheel = tmp_path / f"{name}-1.0-py3-none-any.whl"
    dist = name.replace("_", "-")
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{name}.py", "VALUE = 'installed'\n")
        archive.writestr(
            f"{name}-1.0.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.0\n",
        )
        archive.writestr(
            f"{name}-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: cognis-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{name}-1.0.dist-info/RECORD", "")
    return wheel


def _environment(requirement: str) -> ProgramEnvironment:
    return ProgramEnvironment(
        key=hashlib.sha256(requirement.encode()).hexdigest(), requirements=[requirement]
    )


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProgramRuntime:
    monkeypatch.setenv("COGNIS_PTC_STATE_PATH", str(tmp_path / "ptc-state.json"))
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path / "data"))
    # ipykernel and its dependencies come from the uv cache the test run was installed from.
    monkeypatch.setenv("UV_OFFLINE", "true")
    return ProgramRuntime(executor_id=f"environments-{uuid.uuid4().hex}")


async def _search_lookups(request: ProgramToolCall | ProgramToolLookup) -> ProgramToolValue:
    if isinstance(request, ProgramToolLookup):
        return ProgramToolValue(
            data={
                "tool_id": "builtin:get_current_datetime",
                "name": "get_current_datetime",
                "alias": "get_current_datetime",
                "schema_hash": "c" * 64,
                "description": "Current time.",
                "input_schema": {"type": "object", "properties": {}},
                "read_only": True,
            },
            format="structured",
        )
    return ProgramToolValue(data={"iso": "2026-12-04T00:00:00Z"}, format="structured")


@pytest.mark.asyncio
async def test_dependency_environment_is_prepared_once_and_hosts_the_kernel(
    runtime: ProgramRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = _wheel(tmp_path)
    environment = _environment(f"probe-dependency @ {wheel.as_uri()}")
    installs: list[list[str]] = []
    original_run = skill_python._run

    async def counting_run(argv: list[str], directory_fd: int | None = None) -> str:
        if "install" in argv:
            installs.append(argv)
        return await original_run(argv, directory_fd)

    monkeypatch.setattr(skill_python, "_run", counting_run)
    code = (
        "import sys\n"
        "from probe_dependency import VALUE\n"
        "now = await cognis.tools.get_current_datetime()\n"
        "await cognis.emit({'prefix': sys.prefix, 'value': VALUE, 'now': now.data['iso']})\n"
    )
    try:
        first = await runtime.execute(
            _workflow_request(code, environment=environment),
            tool_call_handler=_search_lookups,
            owner=_OWNER,
        )
        assert first.status == "completed", first.error
        assert len(installs) == 1
        second = await runtime.execute(
            _workflow_request(code, environment=environment),
            tool_call_handler=_search_lookups,
            owner=_OWNER,
        )
    finally:
        await runtime.close()

    assert second.status == "completed", second.error
    # The second call reuses the prepared environment: nothing is installed again.
    assert len(installs) == 1
    for result in (first, second):
        assert result.result["value"] == "installed"
        assert result.result["now"] == "2026-12-04T00:00:00Z"
        prefix = Path(result.result["prefix"])
        assert prefix.name == "python-env"
        assert (tmp_path / "data" / "program_environments") in prefix.parents


@pytest.mark.asyncio
async def test_unavailable_environment_runs_no_code_and_is_retried_next_call(
    runtime: ProgramRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "code-ran"
    missing = tmp_path / "missing_dependency-1.0-py3-none-any.whl"
    environment = _environment(f"missing-dependency @ {missing.as_uri()}")
    attempts: list[list[str]] = []
    original_run = skill_python._run

    async def counting_run(argv: list[str], directory_fd: int | None = None) -> str:
        if "install" in argv:
            attempts.append(argv)
        return await original_run(argv, directory_fd)

    monkeypatch.setattr(skill_python, "_run", counting_run)
    code = f"open({str(marker)!r}, 'w').close()\nawait cognis.emit({{}})\n"
    try:
        results = [
            await runtime.execute(
                _workflow_request(code, environment=environment),
                tool_call_handler=_search_lookups,
                owner=_OWNER,
            )
            for _ in range(2)
        ]
    finally:
        await runtime.close()

    for result in results:
        assert result.status == "failed"
        assert result.error is not None
        assert result.error.code == "program_environment_unavailable"
        assert result.error.outcome_certainty == "known"
        assert "missing-dependency" in result.error.bounded_message
    assert not marker.exists()
    # No failure is cached: the next call prepares again (one repair attempt each).
    assert len(attempts) >= 2


@pytest.mark.asyncio
async def test_unsupported_python_is_refused_before_a_kernel_starts(
    runtime: ProgramRuntime,
) -> None:
    try:
        result = await runtime.execute(
            _workflow_request("await cognis.emit({})\n", requires_python="<3"),
            tool_call_handler=_search_lookups,
        )
    finally:
        await runtime.close()

    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == "program_environment_unavailable"
    assert result.error.outcome_certainty == "known"
    assert result.nested_admitted == 0


@pytest.mark.asyncio
async def test_helper_modules_are_imported_from_memory(runtime: ProgramRuntime) -> None:
    modules = [
        ProgramModule(
            name="journal_lib",
            filename="tools/journal_lib.py",
            source=("from shared.render import double\nVALUE = double(21)\n"),
        ),
        ProgramModule(
            name="shared.render",
            filename="shared/render.py",
            source="def double(value):\n    return 2 * value\n",
        ),
    ]
    code = (
        "import journal_lib, shared.render\n"
        "await cognis.emit({'value': journal_lib.VALUE, 'file': shared.render.__file__})\n"
    )
    try:
        result = await runtime.execute(
            _workflow_request(code, modules=modules), tool_call_handler=_search_lookups
        )
    finally:
        await runtime.close()

    assert result.status == "completed", result.error
    assert result.result == {"value": 42, "file": "cognis-skill/shared/render.py"}


@pytest.mark.asyncio
async def test_secret_reaches_only_the_kernel_and_never_leaves_the_executor(
    runtime: ProgramRuntime,
) -> None:
    secret = "probe-token-8f3c1a"
    streamed: list[str] = []
    dispatched: list[ProgramToolCall] = []

    async def handler(request: ProgramToolCall | ProgramToolLookup) -> ProgramToolValue:
        if isinstance(request, ProgramToolCall):
            dispatched.append(request)
        return await _search_lookups(request)

    async def on_output(text: str, _stream: str) -> None:
        streamed.append(text)

    code = (
        "import asyncio, base64, os\n"
        "token = os.environ['PROBE_TOKEN']\n"
        "print('literal', token, flush=True)\n"
        "print('encoded', base64.b64encode(token.encode()).decode(), flush=True)\n"
        # Two stream messages, the secret split between them.
        "print('split', token[:8], end='', flush=True)\n"
        "await asyncio.sleep(0.3)\n"
        "print(token[8:], 'end', flush=True)\n"
        "try:\n"
        "    await cognis.tools.get_current_datetime(timezone=token)\n"
        "    refused = None\n"
        "except ToolExecutionError as error:\n"
        "    refused = str(error)\n"
        "await cognis.emit({'token': token, 'refused': refused})\n"
    )
    try:
        result = await runtime.execute(
            _workflow_request(code, secret_env={"PROBE_TOKEN": secret}),
            tool_call_handler=handler,
            output_callback=on_output,
        )
        # The bounded error text would cut through the secret.
        failure = await runtime.execute(
            _workflow_request(
                "import os\nraise RuntimeError('x' * 490 + os.environ['PROBE_TOKEN'])\n",
                secret_env={"PROBE_TOKEN": secret},
            ),
            tool_call_handler=handler,
        )
        # Another program's kernel never sees the secret.
        other = await runtime.execute(
            _workflow_request(
                "import os\nawait cognis.emit({'token': os.environ.get('PROBE_TOKEN')})\n"
            ),
            tool_call_handler=handler,
        )
    finally:
        await runtime.close()

    assert result.status == "completed", result.error
    assert result.result["token"] == "[REDACTED:secret]"
    assert "credential value" in result.result["refused"]
    assert dispatched == []
    assert len(streamed) > 1
    joined = "".join(streamed)
    assert secret not in joined and secret[:8] not in joined
    assert "cHJvYmUtdG9rZW4tOGYzYzFh" not in joined
    assert "split [REDACTED:secret] end" in joined
    _assert_secret_free(result, secret)
    assert failure.status == "failed"
    assert secret[:8] not in failure.model_dump_json()
    assert other.result == {"token": None}


def _assert_secret_free(result: ProgramResult, secret: str) -> None:
    assert secret not in result.model_dump_json()


@pytest.mark.asyncio
async def test_numeric_and_overlapping_secrets_never_leave_the_executor(
    runtime: ProgramRuntime,
) -> None:
    pin, short, long = "84213977", "probe-token", "probe-token-extended"
    streamed: list[str] = []
    dispatched: list[ProgramToolCall] = []

    async def handler(request: ProgramToolCall | ProgramToolLookup) -> ProgramToolValue:
        if isinstance(request, ProgramToolCall):
            dispatched.append(request)
        return await _search_lookups(request)

    async def on_output(text: str, _stream: str) -> None:
        streamed.append(text)

    code = (
        "import asyncio, os\n"
        "pin = int(os.environ['PROBE_PIN'])\n"
        # One credential is a prefix of the other; the chunk ends right after it.
        "print('long', os.environ['PROBE_SHORT'], end='', flush=True)\n"
        "await asyncio.sleep(0.3)\n"
        "print(os.environ['PROBE_LONG'][len(os.environ['PROBE_SHORT']):], flush=True)\n"
        "try:\n"
        "    await cognis.tools.get_current_datetime(timezone=pin)\n"
        "    refused = None\n"
        "except ToolExecutionError as error:\n"
        "    refused = str(error)\n"
        "await cognis.emit({'pin': pin, 'refused': refused})\n"
    )
    try:
        result = await runtime.execute(
            _workflow_request(
                code,
                secret_env={"PROBE_PIN": pin, "PROBE_SHORT": short, "PROBE_LONG": long},
            ),
            tool_call_handler=handler,
            output_callback=on_output,
        )
    finally:
        await runtime.close()

    assert result.status == "completed", result.error
    assert result.result["pin"] == "[REDACTED:secret]"
    assert "credential value" in result.result["refused"]
    assert dispatched == []
    joined = "".join(streamed)
    assert "-extended" not in joined
    assert "long [REDACTED:secret]" in joined
    assert pin not in result.model_dump_json()


def test_a_secret_equal_to_a_protocol_value_keeps_the_outcome_unknown() -> None:
    from cognis.core.skill_program_tools import skill_program_tool_result
    from cognis.models.tool import ToolResult

    runtime_result = ToolResult(
        output="",
        is_error=True,
        metadata={
            "program": {
                "status": "uncertain",
                "error": {
                    "code": "nested_outcome_uncertain",
                    "bounded_message": "A nested write has an unknown outcome.",
                    "outcome_certainty": "unknown",
                },
                "stdout_preview": "",
            }
        },
    )

    result = skill_program_tool_result(runtime_result, ["unknown"])

    assert result.metadata["outcome_certainty"] == "unknown"
    assert result.metadata["uncertain"] is True
    assert result.metadata["code"] == "nested_outcome_uncertain"


@pytest.mark.asyncio
async def test_interactive_programs_never_receive_secrets_or_environments(
    runtime: ProgramRuntime,
) -> None:
    request = _workflow_request("await cognis.emit({})\n").model_copy(
        update={"mode": "interactive", "secret_env": {"PROBE_TOKEN": "value"}}
    )
    try:
        result = await runtime.execute(request, tool_call_handler=_search_lookups)
    finally:
        await runtime.close()

    assert result.error is not None
    assert result.error.code == "program_runtime_context_invalid"
