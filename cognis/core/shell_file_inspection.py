"""Recognise bash commands that only inspect files, for a turn-local tool hint.

Models often read and search files through ``bash`` (``cat``, ``sed -n``,
``grep``, ``find``) when dedicated file tools are visible. This module only
classifies a command; it never blocks one. Classification is conservative:
anything it cannot read with confidence (substitutions, heredocs,
redirections, background jobs, unknown programs) is not file inspection, so a
missed hint is the usual failure mode. A misread quoted operator can at worst
split a command into pieces that must each be an inspection program, so it
never labels a command with side effects as inspection.
"""

from __future__ import annotations

import re
import shlex

# Programs whose read-only use has a dedicated file tool (read, grep, glob,
# list_directory). Other read-only programs (git, wc, jq) have no equivalent.
_INSPECTION_PROGRAMS = frozenset(
    {"cat", "head", "tail", "nl", "sed", "grep", "egrep", "fgrep", "rg", "find", "ls", "tree"}
)
# find actions that run commands, write files or delete.
_FIND_SIDE_EFFECTS = frozenset(
    {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
)
_OPERATORS = frozenset({"&&", "||", ";", "|"})
_DISCARDED_STDERR = frozenset({"2>/dev/null"})
_UNREADABLE = re.compile(r"\$\(|`|<<|<\(|>\(")


def _segments(command: str) -> list[list[str]] | None:
    if _UNREADABLE.search(command):
        return None
    lexer = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in _OPERATORS:
            segments.append([])
        elif set(token) <= set(";&|"):
            # Background jobs and unusual operator runs are not plain inspection.
            return None
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _inspects_files(tokens: list[str]) -> bool:
    arguments = [token for token in tokens[1:] if token not in _DISCARDED_STDERR]
    if any("<" in token or ">" in token for token in arguments):
        return False
    program = tokens[0].rsplit("/", 1)[-1]
    if program not in _INSPECTION_PROGRAMS:
        return False
    if program == "sed":
        # Only printing; an in-place edit or a script without -n is not a read.
        return "-n" in arguments and not any(
            token.startswith(("-i", "--in-place")) for token in arguments
        )
    if program == "find":
        return not any(token in _FIND_SIDE_EFFECTS for token in arguments)
    return True


def is_shell_file_inspection(command: object) -> bool:
    """Return whether a bash command only reads, searches or lists files.

    A leading ``cd <dir>`` is allowed; every other segment of the command,
    including each side of a pipe, must be an inspection program.
    """
    if not isinstance(command, str) or not command.strip():
        return False
    segments = _segments(command)
    if not segments:
        return False
    if segments[0][0] == "cd" and len(segments[0]) <= 2:
        segments = segments[1:]
    return bool(segments) and all(_inspects_files(segment) for segment in segments)


_TOOL_PURPOSES = (
    ("read", "file contents"),
    ("grep", "content search"),
    ("glob", "finding files by name"),
    ("list_directory", "directory listings"),
)


def shell_file_inspection_hint(visible_tool_names: set[str] | frozenset[str]) -> str | None:
    """Return the hint naming the visible file tools, or None without ``read``."""
    if "read" not in visible_tool_names:
        return None
    tools = ", ".join(
        f"`{name}` for {purpose}" for name, purpose in _TOOL_PURPOSES if name in visible_tool_names
    )
    return (
        "Tool hint: recent `bash` calls only read, searched or listed files. "
        f"Use the visible file tools instead: {tools}. They return line-numbered, "
        "bounded output. Keep `bash` for git, builds, tests, package managers and "
        "other commands that have no dedicated tool."
    )
