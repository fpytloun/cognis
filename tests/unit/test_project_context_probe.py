from __future__ import annotations

from pathlib import Path

import pytest

from cognis.models.tool import ExecutorCapabilities, ExecutorHandle
from cognis.tools.executor.project_context import handle_project_context_probe
from cognis.tools.registry import ToolExecutionContext


def _context(
    *, workspace_root: str | None = None, working_directory: str | None = None
) -> ToolExecutionContext:
    runtime_metadata: dict[str, object] = {}
    if workspace_root is not None:
        runtime_metadata["workspace_root"] = workspace_root
    if working_directory is not None:
        runtime_metadata["working_directory"] = working_directory
    return ToolExecutionContext(
        executor_handle=ExecutorHandle(
            executor_id="exec-1",
            executor_type="in_process",
            capabilities=ExecutorCapabilities(),
        ),
        runtime_metadata=runtime_metadata,
        shared_runtime_metadata=runtime_metadata,
    )


@pytest.mark.asyncio
async def test_project_context_probe_loads_nearest_agents_file(tmp_path: Path) -> None:
    project_root = tmp_path / "cognis"
    nested = project_root / "ui" / "src"
    nested.mkdir(parents=True)
    (project_root / ".git").mkdir()
    (project_root / "AGENTS.md").write_text("Use pytest.\n", encoding="utf-8")

    result = await handle_project_context_probe(
        {"path": str(nested), "path_kind": "directory"},
        _context(),
    )

    payload = result.metadata["project_context"]
    assert payload["status"] == "loaded"
    assert payload["project_root"] == str(project_root)
    assert payload["source_path"] == str(project_root / "AGENTS.md")
    assert "Instructions for project at" in payload["content"]


@pytest.mark.asyncio
async def test_project_context_probe_uses_project_hints_under_common_roots(tmp_path: Path) -> None:
    project_root = tmp_path / "src" / "cognis"
    project_root.mkdir(parents=True)
    (project_root / "pyproject.toml").write_text("[project]\nname='cognis'\n", encoding="utf-8")
    (project_root / "AGENTS.md").write_text("Run unit tests.\n", encoding="utf-8")

    result = await handle_project_context_probe(
        {
            "path": None,
            "path_kind": "directory",
            "hint_text": "Inspect the cognis project",
            "fallback_home": str(tmp_path),
        },
        _context(),
    )

    payload = result.metadata["project_context"]
    assert payload["status"] == "loaded"
    assert payload["project_root"] == str(project_root)


@pytest.mark.asyncio
async def test_project_context_probe_allows_explicit_path_outside_current_workspace(
    tmp_path: Path,
) -> None:
    current_workspace = tmp_path / "current"
    current_workspace.mkdir()
    target_project = tmp_path / "obsidian"
    target_project.mkdir()
    (target_project / ".git").mkdir()
    (target_project / "AGENTS.md").write_text("Use markdown notes.\n", encoding="utf-8")

    result = await handle_project_context_probe(
        {"path": str(target_project), "path_kind": "directory"},
        _context(workspace_root=str(current_workspace), working_directory=str(current_workspace)),
    )

    payload = result.metadata["project_context"]
    assert payload["status"] == "loaded"
    assert payload["project_root"] == str(target_project)
    assert payload["source_path"] == str(target_project / "AGENTS.md")


async def _probe_body(project_root: Path) -> str:
    result = await handle_project_context_probe(
        {"path": str(project_root), "path_kind": "directory"}, _context()
    )
    content = result.metadata["project_context"]["content"]
    return content.split("<project_instructions>\n", 1)[1].rsplit("\n</project_instructions>", 1)[0]


@pytest.mark.asyncio
async def test_repository_sized_instructions_load_whole(tmp_path: Path) -> None:
    # About the size of this repository's AGENTS.md, with its tail last.
    text = "# Rules\n" + "word " * 8_000 + "\n## Tail\n\nLast rule.\n"
    (tmp_path / ".git").mkdir()
    (tmp_path / "AGENTS.md").write_text(text, encoding="utf-8")

    assert await _probe_body(tmp_path) == text.strip()


@pytest.mark.asyncio
async def test_oversized_instructions_name_the_rest(tmp_path: Path) -> None:
    line = "é" * 99 + "\n"  # 199 bytes per line
    (tmp_path / ".git").mkdir()
    (tmp_path / "AGENTS.md").write_text("\n\n" + line * 400, encoding="utf-8")
    source = tmp_path / "AGENTS.md"

    body = await _probe_body(tmp_path)

    # The file is 2 + 400 * 199 bytes on disk. Two blank lines and 321 whole
    # lines (without the last line break) fit in 64,000 bytes.
    assert body == (
        line * 320
        + line.rstrip("\n")
        + f"\n\n[Truncated: {source} is 79,602 bytes; only the first 63,880 bytes are shown "
        f"above. Read the rest with read(file_path='{source}', offset=324).]"
    )


@pytest.mark.asyncio
async def test_a_first_line_longer_than_the_cap_states_what_read_can_reach(
    tmp_path: Path,
) -> None:
    # One ASCII byte, then 2-byte characters: byte 64,000 is inside a character.
    (tmp_path / ".git").mkdir()
    (tmp_path / "AGENTS.md").write_text("a" + "é" * 40_000 + "\ntail\n", encoding="utf-8")
    source = tmp_path / "AGENTS.md"

    body = await _probe_body(tmp_path)

    assert body == (
        "a"
        + "é" * 31_999
        + f"\n\n[Truncated: {source} is 80,007 bytes; only the first 63,999 bytes are shown "
        "above. Line 1 is longer than that and its remainder is not shown; read() shows "
        "only the first 2,000 characters of a line. The following lines start at "
        f"read(file_path='{source}', offset=2).]"
    )


@pytest.mark.asyncio
async def test_crlf_instructions_are_cut_at_a_line_break(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "AGENTS.md").write_bytes((b"x" * 98 + b"\r\n") * 700)
    source = tmp_path / "AGENTS.md"

    body = await _probe_body(tmp_path)

    # 100-byte lines: the 640th line break is byte 63,999.
    assert body == (
        ("x" * 98 + "\n") * 639
        + "x" * 98
        + f"\n\n[Truncated: {source} is 70,000 bytes; only the first 63,999 bytes are shown "
        f"above. Read the rest with read(file_path='{source}', offset=641).]"
    )


@pytest.mark.asyncio
async def test_crlf_instructions_under_the_cap_use_plain_line_breaks(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "AGENTS.md").write_bytes(b"# Rules\r\n\r\nUse pytest.\r\n")

    assert await _probe_body(tmp_path) == "# Rules\n\nUse pytest."


async def _repo_identity(project_root: Path) -> str | None:
    result = await handle_project_context_probe(
        {"path": str(project_root), "path_kind": "directory"}, _context()
    )
    return result.metadata["project_context"].get("repo_identity")


def _linked_worktree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Lay out a main repository and a linked worktree as git does."""

    common = tmp_path / "repo" / ".git"
    (common / "worktrees" / "wt").mkdir(parents=True)
    (common / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    git_dir = common / "worktrees" / "wt"
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    (git_dir / "gitdir").write_text(f"{worktree / '.git'}\n", encoding="utf-8")
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    return common, worktree, git_dir


@pytest.mark.asyncio
async def test_a_linked_worktree_reports_its_common_dir(tmp_path: Path) -> None:
    common, worktree, _ = _linked_worktree(tmp_path.resolve())

    assert await _repo_identity(worktree) == str(common)


@pytest.mark.asyncio
async def test_worktree_metadata_that_does_not_point_back_gives_no_identity(
    tmp_path: Path,
) -> None:
    _, worktree, git_dir = _linked_worktree(tmp_path.resolve())
    (git_dir / "gitdir").write_text("/elsewhere/.git\n", encoding="utf-8")

    assert await _repo_identity(worktree) is None


@pytest.mark.asyncio
async def test_a_pointer_outside_a_worktrees_directory_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cognis.tools.executor import project_context

    root = tmp_path.resolve()
    _, worktree, _ = _linked_worktree(root)
    # A pointer to an arbitrary directory that carries plausible metadata.
    elsewhere = root / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "gitdir").write_text(f"{worktree / '.git'}\n", encoding="utf-8")
    (elsewhere / "commondir").write_text(".\n", encoding="utf-8")
    (elsewhere / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (worktree / ".git").write_text(f"gitdir: {elsewhere}\n", encoding="utf-8")
    opened: list[Path] = []
    original = project_context._read_pointer

    def recording(path: Path) -> str | None:
        opened.append(path)
        return original(path)

    monkeypatch.setattr(project_context, "_read_pointer", recording)

    assert await _repo_identity(worktree) is None
    assert opened == [worktree / ".git"]


@pytest.mark.asyncio
async def test_a_symlinked_git_dir_gives_no_identity(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "real.git").mkdir()
    (root / "real.git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    project = root / "project"
    project.mkdir()
    (project / ".git").symlink_to(root / "real.git")
    (project / "AGENTS.md").write_text("rules\n", encoding="utf-8")

    assert await _repo_identity(project) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pointer",
    [b"gitdir: " + b"x" * 5000 + b"\n", b"gitdir: \xff\xfe/bad\n", b"not a pointer\n"],
    ids=["oversized", "invalid-utf8", "no-gitdir-prefix"],
)
async def test_malformed_git_pointer_gives_no_identity(tmp_path: Path, pointer: bytes) -> None:
    _, worktree, _ = _linked_worktree(tmp_path.resolve())
    (worktree / ".git").write_bytes(pointer)

    assert await _repo_identity(worktree) is None


@pytest.mark.asyncio
async def test_project_discovery_does_not_block_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time

    from cognis.tools.executor import project_context

    discover = project_context._discover_project_context

    def slow_discover(**kwargs: object) -> dict[str, object]:
        time.sleep(0.3)
        return discover(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(project_context, "_discover_project_context", slow_discover)
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    await handle_project_context_probe(
        {"path": str(tmp_path), "path_kind": "directory"}, _context()
    )
    ticker.cancel()

    assert ticks >= 10
