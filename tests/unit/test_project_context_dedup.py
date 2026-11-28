"""AGENTS.md loaded from several git worktrees of one repository is exposed once."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.core.agent_loop import CHAT_POLICY, AgentLoop, PauseWaiter, SessionLock, StepContext
from cognis.core.context import events_to_messages
from cognis.core.context_projection import project_tool_history, projection_decisions_from_diff
from cognis.core.message_markers import TOKEN_ESTIMATE
from cognis.core.project_context import (
    ProjectContextEntry,
    build_project_instruction_message,
    deduplicate_project_context,
    project_context_event_data,
    project_context_exposure_message,
    project_exposure_metadata,
)
from cognis.core.runtime import build_local_executor_environment
from cognis.core.session_cache import SessionCache
from cognis.core.tool_result_context import project_context_exposure
from cognis.models.agent import AgentDefinition
from cognis.models.session import EventAppendResult, SessionEvent, SessionModel
from cognis.models.tool import ExecutorCapabilities, ExecutorHandle, ToolCall, ToolResult
from cognis.models.workflow import StepDefinition
from cognis.tools.executor.project_context import handle_project_context_probe
from cognis.tools.registry import ToolExecutionContext

SESSION_ID = "sess-dedup"
INTRO = "# Repo rules\n\nIntro line.\n\n"
BUILD = "## Build\n\nRun make.\n\n"
EDITED_BUILD = "## Build\n\nRun make test.\n\n"
STYLE = "## Style\n\nUse black.\n"


class _Intaris:
    """In-memory durable event owner."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def record_events(
        self, *, events: list[SessionEvent], **_kwargs: Any
    ) -> EventAppendResult:
        first = len(self.events) + 1
        for event in events:
            self.events.append(
                {"seq": len(self.events) + 1, "type": event.type, "data": dict(event.data)}
            )
        return EventAppendResult(
            ok=True, count=len(events), first_seq=first, last_seq=len(self.events)
        )

    async def read_events(self, *_args: Any, after_seq: int = 0, **_kwargs: Any) -> Any:
        selected = [event for event in self.events if event["seq"] > after_seq]
        return SimpleNamespace(events=selected, last_seq=len(self.events), has_more=False)


class _ProbeExecutor:
    """Runs the real executor probe handler in process."""

    async def tool_execute(
        self, tool_call: ToolCall, timeout_seconds: int | None = None
    ) -> ToolResult:
        del timeout_seconds
        return await handle_project_context_probe(
            tool_call.arguments,
            ToolExecutionContext(
                executor_handle=ExecutorHandle(
                    executor_id="exec-1",
                    executor_type="in_process",
                    capabilities=ExecutorCapabilities(),
                ),
                runtime_metadata={},
                shared_runtime_metadata={},
            ),
        )

    async def rpc_call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        del method, params
        return {"acknowledged": True}


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def worktrees(tmp_path: Path) -> dict[str, Path]:
    base = tmp_path.resolve()
    main = base / "repo"
    main.mkdir()
    (main / "AGENTS.md").write_text(INTRO + BUILD + STYLE, encoding="utf-8")
    _git("init", "-q", "-b", "main", cwd=main)
    _git("add", "AGENTS.md", cwd=main)
    _git("commit", "-q", "-m", "init", cwd=main)
    _git("worktree", "add", "-q", "-b", "same", str(base / "repo-same"), cwd=main)
    _git("worktree", "add", "-q", "-b", "edit", str(base / "repo-edit"), cwd=main)
    (base / "repo-edit" / "AGENTS.md").write_text(INTRO + EDITED_BUILD + STYLE, encoding="utf-8")
    return {"main": main, "same": base / "repo-same", "edit": base / "repo-edit"}


def _agent_loop(intaris: _Intaris, cache: SessionCache) -> AgentLoop:
    return AgentLoop(
        providers=SimpleNamespace(llm=SimpleNamespace(), guardrails=intaris),
        session_manager=SimpleNamespace(),
        session_cache=cache,
        context_assembler=SimpleNamespace(),
        compaction_strategy=SimpleNamespace(),
        tool_router=SimpleNamespace(),
        remember_queue=SimpleNamespace(),
        event_bus=SimpleNamespace(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
    )


def _session() -> SessionModel:
    return SessionModel(
        session_id="sess-dedup",
        intaris_session_id="sess-dedup",
        conversation_id="conv-dedup",
        user_email="user@example.com",
        agent_id="agent-1",
    )


def _ctx(session: SessionModel, turn_id: str = "turn-1") -> StepContext:
    return StepContext(
        step_definition=StepDefinition(name="direct", type="run", prompt=""),
        session=session,
        turn_id=turn_id,
        conversation=SimpleNamespace(
            conversation_id="conv-dedup",
            context=SimpleNamespace(type="web", ref=None, platform_data={}),
        ),
        agent=AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
        policy=CHAT_POLICY,
        user_message="work",
        executor_connection=_ProbeExecutor(),
        executor_environment=build_local_executor_environment(
            executor_id="exec-1", executor_type="in_process", source="test"
        ),
    )


class _Session:
    """One Cognis session driven through the real agent loop and session cache."""

    def __init__(self, intaris: _Intaris) -> None:
        self.intaris = intaris
        self.session = _session()
        self.cache = SessionCache(intaris)
        self.loop = _agent_loop(intaris, self.cache)

    async def start(self) -> None:
        await self.cache.refresh(self.session)

    async def touch(self, root: Path, turn_id: str) -> ProjectContextEntry | None:
        """Touch a worktree and expose what the loop loads, as the tool loop does."""

        ctx = _ctx(self.session, turn_id)
        entry = await self.loop._maybe_probe_and_store_project_context(
            ctx, raw_path=str(root), path_kind="directory"
        )
        if entry is not None and entry.content is not None:
            _, audit = project_context_exposure(
                project_context_exposure_message(
                    entry.content, exposure_metadata=project_exposure_metadata(entry)
                )
            )
            await self.loop._record_outgoing_audit_messages(ctx, audit_messages=[audit])
        return entry

    async def record(self, *events: SessionEvent) -> None:
        await self.intaris.record_events(events=list(events))
        await self.cache.refresh(self.session)


def _turn_end() -> list[SessionEvent]:
    return [
        SessionEvent(type="assistant_message", data={"content": "ok"}),
        SessionEvent(type="user_message", data={"content": "current"}),
    ]


async def _load_all(worktrees: dict[str, Path]) -> tuple[_Intaris, list[ProjectContextEntry]]:
    """Load each worktree through the agent loop and expose it as the tool loop does."""

    run = _Session(_Intaris())
    await run.start()
    await run.record(SessionEvent(type="user_message", data={"content": "a"}))
    loaded: list[ProjectContextEntry] = []
    for name in ("main", "same", "edit"):
        entry = await run.touch(worktrees[name], "turn-1")
        assert entry is not None and entry.content is not None
        loaded.append(entry)
    await run.record(*_turn_end())
    return run.intaris, loaded


async def _project_and_persist(run: _Session) -> None:
    """Project the prompt and record the decisions as live delivery does."""

    messages = events_to_messages(run.intaris.events)
    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=len)
    decisions = projection_decisions_from_diff(messages, projection.messages)
    await run.record(
        SessionEvent(
            type="lifecycle",
            data={
                "event": "context_projection",
                "decisions": [
                    {"call_id": key, **decision}
                    for key, items in decisions.items()
                    for decision in items
                ],
            },
        )
    )


def _exposure_roots(events: list[dict[str, Any]], *, after: int = 0) -> list[str]:
    return [
        str(event["data"]["content"]).split("\n", 1)[0]
        for event in events
        if event["seq"] > after and event["data"].get("source") == "project_context_exposure"
    ]


def _first_line(root: Path) -> str:
    return f"Instructions for project at {root} loaded from {root}/AGENTS.md."


@pytest.mark.asyncio
async def test_returning_to_a_worktree_whose_exposure_was_projected_reexposes_it(
    worktrees: dict[str, Path],
) -> None:
    run = _Session(_Intaris())
    await run.start()
    await run.record(SessionEvent(type="user_message", data={"content": "a"}))
    main = await run.touch(worktrees["main"], "turn-1")
    edit = await run.touch(worktrees["edit"], "turn-1")
    same = await run.touch(worktrees["same"], "turn-1")
    assert (main and main.exposure_kind, edit and edit.exposure_kind) == ("full", "full")
    assert same is not None and same.exposure_kind == "reference"
    await run.record(*_turn_end())
    await _project_and_persist(run)
    head = run.intaris.events[-1]["seq"]

    # Still visible: touching them again in a later turn exposes nothing.
    assert await run.touch(worktrees["main"], "turn-2") is None
    assert await run.touch(worktrees["same"], "turn-2") is None
    returned = await run.touch(worktrees["edit"], "turn-2")

    assert returned is not None
    assert returned.content == edit.content
    assert _exposure_roots(run.intaris.events, after=head) == [_first_line(worktrees["edit"])]
    # A cold replica rebuilt from Intaris agrees that it is visible again.
    cold = _Session(run.intaris)
    await cold.start()
    assert await cold.touch(worktrees["edit"], "turn-3") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("with_preamble", [False, True], ids=["first-preamble", "update"])
async def test_a_turn_targeting_a_worktree_whose_exposure_was_projected_delivers_it(
    worktrees: dict[str, Path], with_preamble: bool
) -> None:
    from tests.unit.test_context_projection_run_step import (
        _ReplicaIntaris,
        _run_replica_turn,
        _UnderestimatingTokenizerLLM,
    )

    intaris = _ReplicaIntaris([])
    llm = _UnderestimatingTokenizerLLM()
    if with_preamble:
        # An earlier turn froze the session preamble, so the turn below
        # delivers through a preamble update rather than the first revision.
        await _run_replica_turn(intaris, llm, turn_id="turn-0", text="Hi.")
    run = _Session(intaris)  # type: ignore[arg-type]
    await run.start()
    await run.record(SessionEvent(type="user_message", data={"content": "a"}))
    await run.touch(worktrees["main"], "turn-1")
    edit = await run.touch(worktrees["edit"], "turn-1")
    await run.touch(worktrees["same"], "turn-1")
    assert edit is not None and edit.content is not None
    await run.record(*_turn_end())
    await _project_and_persist(run)
    assert edit.content not in _prompt_text(
        events_to_messages(
            intaris.events, projection_decisions=run.cache.get_projection_decisions(SESSION_ID)
        )
    )
    requests_before = len(llm.requests)

    # The next turn starts in that worktree: its instructions are loaded
    # before assembly and must reach the first model request.
    await _run_replica_turn(
        intaris,
        llm,
        turn_id="turn-2",
        text="Continue in the edit worktree.",
        workspace_root=str(worktrees["edit"]),
        executor=_ProbeExecutor(),
    )
    assert edit.content in _prompt_text(llm.requests[requests_before])

    # Tool admission later in the turn agrees it was delivered.
    cache = SessionCache(intaris)
    await cache.refresh(_session())
    roots = [
        item.project_root for item in cache.visible_project_contexts(SESSION_ID, turn_id="turn-3")
    ]
    assert str(worktrees["edit"]) in roots

    # A later turn starting there again does not repeat it.
    await _run_replica_turn(
        intaris,
        llm,
        turn_id="turn-3",
        text="Still there.",
        workspace_root=str(worktrees["edit"]),
        executor=_ProbeExecutor(),
    )
    assert _prompt_text(llm.requests[-1]).count(edit.content) == 1


@pytest.mark.asyncio
async def test_projection_keeps_the_base_of_a_reference_delivered_in_the_preamble(
    worktrees: dict[str, Path],
) -> None:
    from tests.unit.test_context_projection_run_step import (
        PLACEHOLDER,
        _controller_tool_history,
        _ReplicaIntaris,
        _run_replica_turn,
        _tool_content,
        _UnderestimatingTokenizerLLM,
    )

    class _ResizableLLM(_UnderestimatingTokenizerLLM):
        window = 1_000_000

        async def get_model_info(self, model: str | None, **_: object) -> Any:
            info = await super().get_model_info(model)
            return info.model_copy(
                update={"context_window": self.window, "max_input_tokens": self.window}
            )

    intaris = _ReplicaIntaris(_controller_tool_history(recoverable=40, unrecoverable=0))
    llm = _ResizableLLM()
    await _run_replica_turn(intaris, llm, turn_id="turn-0", text="Hi.")

    # A: delivered in full as a mid-turn exposure notice.
    run = _Session(intaris)  # type: ignore[arg-type]
    await run.start()
    await run.record(SessionEvent(type="user_message", data={"content": "a"}))
    main = await run.touch(worktrees["main"], "turn-1")
    assert main is not None and main.exposure_kind == "full" and main.content is not None
    await run.record(*_turn_end())

    # B: identical text, delivered as a reference in a preamble update.
    await _run_replica_turn(
        intaris,
        llm,
        turn_id="turn-2",
        text="Work in the same worktree.",
        workspace_root=str(worktrees["same"]),
        executor=_ProbeExecutor(),
    )
    same_root = worktrees["same"]
    reference = (
        f"Instructions for project at {same_root} loaded from {same_root}/AGENTS.md.\n"
        f"Project root: {same_root}\n"
        f"Effective working directory: {same_root}\n"
        "\n"
        f"These instructions are identical to those loaded for {worktrees['main']} "
        "(same repository). Follow them for this project too."
    )
    preambles = [
        event["data"]
        for event in intaris.events
        if event["data"].get("event") == "context_preamble"
    ]
    assert reference in str(preambles[-1].get("content"))
    assert not any(
        reference == event["data"].get("content")
        for event in intaris.events
        if event["data"].get("source") == "project_context_exposure"
    )

    # C: a changed file of the same repository, exposed in full later.
    run = _Session(intaris)  # type: ignore[arg-type]
    await run.start()
    await run.record(SessionEvent(type="user_message", data={"content": "c"}))
    edit = await run.touch(worktrees["edit"], "turn-3")
    assert edit is not None and edit.exposure_kind == "full" and edit.content is not None
    await run.record(*_turn_end())

    # A smaller window puts the next turn start above the trigger (about 289k
    # calibrated tokens against a 342k budget), so it projects history.
    llm.window = 360_000
    requests_before = len(llm.requests)
    _, _, compactions = await _run_replica_turn(intaris, llm, turn_id="turn-4", text="Continue.")
    assert compactions == []

    request = llm.requests[requests_before]
    assert PLACEHOLDER in _tool_content(request, "call_history_0")
    prompt = _prompt_text(request)
    assert reference in prompt
    assert main.content in prompt
    assert edit.content in prompt


def _prompt_text(messages: list[dict[str, Any]]) -> str:
    return "\n".join(str(message.get("content")) for message in messages)


@pytest.mark.asyncio
async def test_returning_to_a_worktree_after_rotation_exposes_the_full_file(
    worktrees: dict[str, Path],
) -> None:
    run = _Session(_Intaris())
    await run.start()
    await run.record(SessionEvent(type="user_message", data={"content": "a"}))
    await run.touch(worktrees["main"], "turn-1")
    await run.touch(worktrees["edit"], "turn-1")
    # Rotation copies discovery events into the new session, not the notices.
    rotated = _Intaris()
    rotated.events = [
        {**event, "seq": index}
        for index, event in enumerate(
            (
                event
                for event in run.intaris.events
                if event["data"].get("source") == "project_instructions_dynamic"
            ),
            1,
        )
    ]
    after = _Session(rotated)
    await after.start()

    returned = await after.touch(worktrees["edit"], "turn-2")

    edit_root = worktrees["edit"]
    assert returned is not None
    assert (returned.exposure_kind, returned.base_root) == ("full", None)
    assert returned.content == (
        f"Instructions for project at {edit_root} loaded from {edit_root}/AGENTS.md.\n"
        f"Project root: {edit_root}\n"
        f"Effective working directory: {edit_root}\n"
        "\n"
        "<project_instructions>\n"
        + INTRO
        + EDITED_BUILD
        + STYLE.rstrip("\n")
        + "\n</project_instructions>"
    )


@pytest.mark.asyncio
async def test_worktrees_share_one_full_exposure(worktrees: dict[str, Path]) -> None:
    _, (main, same, edit) = await _load_all(worktrees)
    root, same_root, edit_root = worktrees["main"], worktrees["same"], worktrees["edit"]

    assert main.exposure_kind == "full"
    assert main.repo_identity == str(root / ".git")
    assert same.repo_identity == edit.repo_identity == main.repo_identity
    assert same.content == (
        f"Instructions for project at {same_root} loaded from {same_root}/AGENTS.md.\n"
        f"Project root: {same_root}\n"
        f"Effective working directory: {same_root}\n"
        "\n"
        f"These instructions are identical to those loaded for {root} (same repository). "
        "Follow them for this project too."
    )
    # A changed file of the same repository is exposed in full.
    assert edit.content == (
        f"Instructions for project at {edit_root} loaded from {edit_root}/AGENTS.md.\n"
        f"Project root: {edit_root}\n"
        f"Effective working directory: {edit_root}\n"
        "\n"
        "<project_instructions>\n"
        "# Repo rules\n\nIntro line.\n\n## Build\n\nRun make test.\n\n## Style\n\nUse black."
        "\n</project_instructions>"
    )
    assert (same.exposure_kind, same.base_root) == ("reference", str(root))
    assert (edit.exposure_kind, edit.base_root) == ("full", None)


@pytest.mark.asyncio
async def test_projection_keeps_only_the_latest_exposure_of_a_repository(
    worktrees: dict[str, Path],
) -> None:
    intaris, _ = await _load_all(worktrees)
    messages = events_to_messages(intaris.events)

    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=len)

    exposures = [
        str(m["content"]).split("\n", 1)[0]
        for m in projection.messages
        if str(m.get("content", "")).startswith("Instructions for project")
    ]
    # The reference to main was superseded by the full edit exposure, so
    # nothing refers to main any more.
    edit_root = worktrees["edit"]
    assert exposures == [
        f"Instructions for project at {edit_root} loaded from {edit_root}/AGENTS.md.",
    ]
    decisions = projection_decisions_from_diff(messages, projection.messages)
    replayed = events_to_messages(intaris.events, projection_decisions=decisions)

    def _bytes(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in m.items() if k != TOKEN_ESTIMATE} for m in items]

    assert _bytes(replayed) == _bytes(projection.messages)


def _full(root: str, body: str, *, seq: int, repo: str | None) -> ProjectContextEntry:
    content = build_project_instruction_message(
        project_root=root, source_path=f"{root}/AGENTS.md", content=body
    )
    return deduplicate_project_context(
        ProjectContextEntry(
            project_root=root,
            source_path=f"{root}/AGENTS.md",
            content=content,
            seq=seq,
            repo_identity=repo,
        ),
        [],
    )


def test_executors_without_repo_identity_deduplicate_by_text() -> None:
    base = _full("/src/a", "# Rules\nsame", seq=3, repo=None)
    content = build_project_instruction_message(
        project_root="/src/b", source_path="/src/b/AGENTS.md", content="# Rules\nsame"
    )

    entry = deduplicate_project_context(
        ProjectContextEntry(project_root="/src/b", source_path="/src/b/AGENTS.md", content=content),
        [base],
    )

    assert entry.content == (
        "Instructions for project at /src/b loaded from /src/b/AGENTS.md.\n"
        "Project root: /src/b\n"
        "\n"
        "These instructions are identical to those loaded for /src/a. "
        "Follow them for this project too."
    )


def test_changed_instructions_of_the_same_repository_are_exposed_in_full() -> None:
    base = _full("/src/a", "# Rules\n\n## Build\nv1\n", seq=3, repo="/src/a/.git")
    content = build_project_instruction_message(
        project_root="/src/b", source_path="/src/b/AGENTS.md", content="# Rules\n\n## Build\nv2\n"
    )

    entry = deduplicate_project_context(
        ProjectContextEntry(
            project_root="/src/b",
            source_path="/src/b/AGENTS.md",
            content=content,
            repo_identity="/src/a/.git",
        ),
        [base],
    )

    assert (entry.exposure_kind, entry.content) == ("full", content)


@pytest.mark.asyncio
async def test_a_rotated_reference_without_its_base_is_not_loaded() -> None:
    reference = ProjectContextEntry(
        project_root="/src/b",
        source_path="/src/b/AGENTS.md",
        content="Instructions for project at /src/b ... identical to those loaded for /src/a.",
        repo_identity="/src/a/.git",
        instructions_hash="abc",
        exposure_kind="reference",
        base_root="/src/a",
    )
    intaris = _Intaris()
    await intaris.record_events(
        events=[
            SessionEvent(
                type="developer_message",
                data=project_context_event_data(reference, turn_id="turn-1"),
            )
        ]
    )
    cache = SessionCache(intaris)

    await cache.refresh(_session())

    # The next access to /src/b probes again and exposes the full text.
    assert cache.get_project_context("sess-dedup", "/src/b") is None


@pytest.mark.asyncio
async def test_an_unknown_exposure_kind_is_exposed_again_in_full(
    worktrees: dict[str, Path],
) -> None:
    run = _Session(_Intaris())
    await run.start()
    await run.record(SessionEvent(type="user_message", data={"content": "a"}))
    main = await run.touch(worktrees["main"], "turn-1")
    assert main is not None and main.content is not None
    # A build that knew section deltas recorded one for the edit worktree.
    edit_root = str(worktrees["edit"])
    delta = ProjectContextEntry(
        project_root=edit_root,
        source_path=f"{edit_root}/AGENTS.md",
        content=f"Instructions for project at {edit_root} ... section delta.",
        working_directory=edit_root,
        repo_identity=main.repo_identity,
        instructions_hash="abc",
        exposure_kind="delta",
        base_root=str(worktrees["main"]),
    )
    await run.record(
        SessionEvent(
            type="developer_message", data=project_context_event_data(delta, turn_id="turn-1")
        )
    )
    # ... and delivered it as an exposure notice.
    _, audit = project_context_exposure(
        project_context_exposure_message(
            delta.content or "", exposure_metadata=project_exposure_metadata(delta)
        )
    )
    await run.loop._record_outgoing_audit_messages(
        _ctx(run.session, "turn-1"), audit_messages=[audit]
    )
    await run.record(*_turn_end())

    returned = await run.touch(worktrees["edit"], "turn-2")

    assert returned is not None
    assert (returned.exposure_kind, returned.base_root) == ("full", None)
    assert "Run make test." in (returned.content or "")
