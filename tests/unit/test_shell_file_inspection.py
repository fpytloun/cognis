"""File-inspecting bash calls lead to a rare, appended hint toward the file tools."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.core.agent_loop import CHAT_POLICY, AgentLoop, PauseWaiter, SessionLock, StepContext
from cognis.core.shell_file_inspection import is_shell_file_inspection
from cognis.models.agent import AgentDefinition
from cognis.models.tool import NativeToolDefinition, ToolResult, ToolSource
from cognis.models.workflow import StepDefinition
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_agent_loop import (
    _FakeContextAssembler,
    _NoopEventBus,
    _NoopGuardrails,
    _NoopRememberQueue,
    _NoopSessionCache,
    _NoopSessionManager,
    _SessionStub,
    _test_model_info,
)

HINT_PREFIX = "Tool hint: recent `bash` calls only read"


@pytest.mark.parametrize(
    "command",
    [
        "cat AGENTS.md | head -150",
        "sed -n '160,200p' cognis/core/agent_loop.py",
        "cd ~/src/repo && grep -n 'def run' cognis/*.py | head -20",
        "grep -rn foo src/ 2>/dev/null; ls -la src",
        "find . -name '*.py' -newer setup.cfg",
        "rg -n 'a|b' src",
        "tail -n 50 /var/log/app.log\nnl -ba file.py",
    ],
)
def test_file_inspection_commands_are_recognised(command: str) -> None:
    assert is_shell_file_inspection(command)


@pytest.mark.parametrize(
    "command",
    [
        "git status --short",
        "cd ~/src/repo && uv run pytest tests -q",
        "cat file.py > copy.py",
        "sed -i 's/a/b/' file.py",
        "sed 's/a/b/' file.py",
        "find . -name '*.pyc' -delete",
        "find . -exec rm {} ;",
        "grep -n foo $(git ls-files)",
        "cat <<EOF\nx\nEOF",
        "grep foo file.py | wc -l",
        "tail -f app.log &",
        "grep 'x' file; rm -rf build",
        "cd somewhere",
        "",
    ],
)
def test_other_commands_are_not_file_inspection(command: str) -> None:
    assert not is_shell_file_inspection(command)


class _BashLLM:
    """Runs one bash command per cycle from a fixed list, then answers."""

    def __init__(self, commands: list[str]) -> None:
        self.commands = commands
        self.calls: list[list[dict[str, Any]]] = []

    def count_tokens(self, text: object, model: str | None = None) -> int:
        del model
        return len(str(text)) // 4

    def count_messages_tokens(
        self, messages: list[dict[str, Any]], model: str | None = None
    ) -> int:
        del model
        return sum(len(json.dumps(message, default=str)) for message in messages) // 4

    async def get_model_info(self, model: str | None, **_: object) -> SimpleNamespace:
        del model
        return _test_model_info()

    async def stream_generate(self, messages: list[dict[str, Any]], **kwargs: Any):
        del kwargs
        self.calls.append([dict(message) for message in messages])
        cycle = len(self.calls)
        if cycle > len(self.commands):
            yield {"choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}]}
            return
        yield {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"call_{cycle}",
                                "function": {
                                    "name": "bash",
                                    "arguments": json.dumps({"command": self.commands[cycle - 1]}),
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }


class _Router:
    async def execute(self, *args: object, **kwargs: object) -> ToolResult:
        del args, kwargs
        return ToolResult(output="ok", metadata={"_raw_output": "ok", "original_size": 2})


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    for name, read_only in (("read", True), ("grep", True), ("bash", False)):
        registry.register(
            RegisteredTool(
                definition=NativeToolDefinition(
                    name=name,
                    description=name,
                    parameters={"type": "object", "properties": {}},
                    source=ToolSource(type="executor"),
                    read_only=read_only,
                    category="shell" if name == "bash" else "filesystem",
                )
            )
        )
    return registry


async def _run(commands: list[str]) -> list[list[dict[str, Any]]]:
    llm = _BashLLM(commands)
    loop = AgentLoop(
        providers=SimpleNamespace(llm=llm, guardrails=_NoopGuardrails()),
        session_manager=_NoopSessionManager(),
        session_cache=_NoopSessionCache(),
        context_assembler=_FakeContextAssembler(),
        compaction_strategy=SimpleNamespace(),
        tool_router=_Router(),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        default_max_tool_calls_per_turn=1_000,
        default_max_llm_cycles_per_turn=1_000,
    )
    ctx = StepContext(
        step_definition=StepDefinition(name="direct", type="run", prompt=""),
        session=_SessionStub(
            session_id="sess-shell-hint",
            intaris_session_id="sess-shell-hint",
            mnemory_session_id=None,
            user_email="user@example.com",
            agent_id="agent-1",
        ),
        conversation=SimpleNamespace(conversation_id="conv-shell-hint"),
        agent=AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
        policy=CHAT_POLICY,
        user_message="Look around the repository.",
        user_attachments=[],
        intention_eligible=False,
        tool_registry=_registry(),
    )
    output = await loop.run_step(ctx)
    assert output is not None and output.content == "Done."
    return llm.calls


def _hint_positions(request: list[dict[str, Any]]) -> list[int]:
    return [
        index
        for index, message in enumerate(request)
        if str(message.get("content") or "").startswith(HINT_PREFIX)
    ]


@pytest.mark.asyncio
async def test_hint_follows_three_inspection_calls_and_is_appended_once() -> None:
    commands = ["git status", "cat a.py", "sed -n 1,20p b.py", "grep -n x c.py"] + ["cat d.py"] * 10
    requests = await _run(commands)

    counts = [len(_hint_positions(request)) for request in requests]
    # git status is not inspection; the third inspection call runs in cycle 4,
    # so the fifth request is the first to carry the hint, and it never repeats
    # within the 25-cycle window.
    assert counts[:4] == [0, 0, 0, 0]
    assert counts[4:] == [1] * (len(requests) - 4)
    hint = requests[4][_hint_positions(requests[4])[0]]
    assert hint["role"] == "system"
    assert "`read` for file contents" in hint["content"]
    assert "`grep` for content search" in hint["content"]
    assert "`glob`" not in hint["content"]
    # Appended: every later request keeps the earlier request as its exact prefix.
    for earlier, later in zip(requests[4:], requests[5:], strict=False):
        assert later[: len(earlier)] == earlier


@pytest.mark.asyncio
async def test_no_hint_for_commands_without_a_file_tool_equivalent() -> None:
    requests = await _run(["git status", "uv run pytest -q", "git diff", "make lint"])

    assert all(not _hint_positions(request) for request in requests)
