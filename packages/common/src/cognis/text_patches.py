"""Pure apply_patch envelope and unified-diff parsing."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class PatchHunk:
    """One parsed text replacement."""

    old_text: str
    new_text: str
    old_start: int | None = None
    change_context: str | None = None
    is_end_of_file: bool = False


@dataclass(slots=True)
class PatchOperation:
    """A parsed operation with caller-resolved paths."""

    kind: str
    source_path: Path | None = None
    destination_path: Path | None = None
    hunks: list[PatchHunk] = field(default_factory=list)
    add_content: str = ""


class PatchFormatError(ValueError):
    """Raised when patch input is syntactically invalid."""


def line_stripped(line: str) -> str:
    """Remove a line terminator."""
    return line.rstrip("\r\n")


def _is_patch_envelope_header(stripped: str) -> bool:
    return stripped in {"*** End Patch", "*** End of File"} or stripped.startswith(
        ("*** Update File: ", "*** Add File: ", "*** Delete File: ", "*** Move to: ")
    )


def is_no_newline_marker(stripped: str) -> bool:
    """Identify the standard diff EOF marker."""
    return stripped == "\\ No newline at end of file"


def strip_one_trailing_newline(text: str) -> str:
    """Remove exactly one line terminator."""
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


def strip_last_part_newline(parts: list[str]) -> None:
    """Apply an EOF marker to accumulated content."""
    if parts:
        parts[-1] = strip_one_trailing_newline(parts[-1])


def _apply_no_newline_marker(
    old_parts: list[str], new_parts: list[str], last_line_kind: str | None
) -> None:
    if last_line_kind == "-":
        strip_last_part_newline(old_parts)
    elif last_line_kind == "+":
        strip_last_part_newline(new_parts)
    elif last_line_kind == " ":
        strip_last_part_newline(old_parts)
        strip_last_part_newline(new_parts)


def parse_patch_operations(
    patch_text: str, resolve_path: Callable[[str], Path]
) -> list[PatchOperation]:
    """Parse without filesystem access; the caller owns path policy."""
    stripped = patch_text.lstrip()
    if stripped.startswith("*** Begin Patch"):
        return _parse_patch_envelope(patch_text, resolve_path)
    return _parse_unified_diff(patch_text, resolve_path)


def _parse_patch_envelope(
    patch_text: str, resolve_path: Callable[[str], Path]
) -> list[PatchOperation]:
    lines = patch_text.splitlines(keepends=True)
    if not lines or line_stripped(lines[0]) != "*** Begin Patch":
        raise PatchFormatError("apply_patch must start with `*** Begin Patch`.")

    operations: list[PatchOperation] = []
    index = 1
    while index < len(lines):
        stripped = line_stripped(lines[index])
        if stripped == "*** End Patch":
            trailing = [line for line in lines[index + 1 :] if line.strip()]
            if trailing:
                raise PatchFormatError("Unexpected content after `*** End Patch`.")
            return operations
        if stripped == "*** End of File":
            index += 1
            continue
        if stripped.startswith("*** Update File: "):
            raw_path = stripped[len("*** Update File: ") :].strip()
            if not raw_path:
                raise PatchFormatError("`*** Update File:` requires a path.")
            operation = PatchOperation(
                kind="update",
                source_path=resolve_path(raw_path),
                destination_path=resolve_path(raw_path),
            )
            index += 1
            if index < len(lines):
                move_line = line_stripped(lines[index])
                if move_line.startswith("*** Move to: "):
                    move_path = move_line[len("*** Move to: ") :].strip()
                    if not move_path:
                        raise PatchFormatError("`*** Move to:` requires a path.")
                    operation.kind = "move"
                    operation.destination_path = resolve_path(move_path)
                    index += 1

            while index < len(lines):
                stripped = line_stripped(lines[index])
                if stripped == "*** End of File":
                    index += 1
                    continue
                if _is_patch_envelope_header(stripped) and not stripped.startswith("@@"):
                    break
                if not lines[index].startswith(("@@", "-", "+", " ")):
                    raise PatchFormatError(
                        f"Unexpected line in update patch: {stripped or '<blank>'}"
                    )
                hunk, index = parse_patch_envelope_hunk(lines, index)
                operation.hunks.append(hunk)

            if not operation.hunks and operation.kind != "move":
                raise PatchFormatError("`*** Update File:` requires at least one hunk.")
            operations.append(operation)
            continue

        if stripped.startswith("*** Add File: "):
            raw_path = stripped[len("*** Add File: ") :].strip()
            if not raw_path:
                raise PatchFormatError("`*** Add File:` requires a path.")
            operation = PatchOperation(kind="add", destination_path=resolve_path(raw_path))
            index += 1
            content_parts: list[str] = []
            while index < len(lines):
                stripped = line_stripped(lines[index])
                if stripped == "*** End of File":
                    index += 1
                    continue
                if _is_patch_envelope_header(stripped):
                    break
                if is_no_newline_marker(stripped):
                    strip_last_part_newline(content_parts)
                    index += 1
                    continue
                if not lines[index].startswith("+"):
                    raise PatchFormatError("`*** Add File:` only accepts `+` lines.")
                content_parts.append(lines[index][1:])
                index += 1
            operation.add_content = "".join(content_parts)
            operations.append(operation)
            continue

        if stripped.startswith("*** Delete File: "):
            raw_path = stripped[len("*** Delete File: ") :].strip()
            if not raw_path:
                raise PatchFormatError("`*** Delete File:` requires a path.")
            operation = PatchOperation(kind="delete", source_path=resolve_path(raw_path))
            index += 1
            while index < len(lines):
                stripped = line_stripped(lines[index])
                if stripped == "*** End of File":
                    index += 1
                    continue
                if _is_patch_envelope_header(stripped):
                    break
                raise PatchFormatError("`*** Delete File:` does not accept body content.")
            operations.append(operation)
            continue

        raise PatchFormatError(f"Unknown patch header: {stripped or '<blank>'}")

    raise PatchFormatError("apply_patch is missing `*** End Patch`.")


def parse_patch_envelope_hunk(lines: list[str], start_index: int) -> tuple[PatchHunk, int]:
    """Parse an envelope or native update hunk."""
    header = line_stripped(lines[start_index])
    change_context = None
    if lines[start_index].startswith("@@"):
        if header.startswith("@@ "):
            change_context = header[3:]
        index = start_index + 1
    else:
        # Codex accepts the first update chunk directly after
        # `*** Update File:` without an explicit `@@` marker.
        index = start_index
    old_parts: list[str] = []
    new_parts: list[str] = []
    last_line_kind: str | None = None
    is_end_of_file = False
    while index < len(lines):
        stripped = line_stripped(lines[index])
        if lines[index].startswith("@@") or _is_patch_envelope_header(stripped):
            if stripped == "*** End of File":
                is_end_of_file = True
                index += 1
            break
        if is_no_newline_marker(stripped):
            _apply_no_newline_marker(old_parts, new_parts, last_line_kind)
            index += 1
            continue
        line = lines[index]
        if line.startswith("-"):
            old_parts.append(line[1:])
            last_line_kind = "-"
        elif line.startswith("+"):
            new_parts.append(line[1:])
            last_line_kind = "+"
        elif line.startswith(" "):
            content = line[1:]
            old_parts.append(content)
            new_parts.append(content)
            last_line_kind = " "
        else:
            raise PatchFormatError(f"Invalid hunk line: {line_stripped(line) or '<blank>'}")
        index += 1
    return (
        PatchHunk(
            old_text="".join(old_parts),
            new_text="".join(new_parts),
            change_context=change_context,
            is_end_of_file=is_end_of_file,
        ),
        index,
    )


def _parse_unified_diff(
    patch_text: str, resolve_path: Callable[[str], Path]
) -> list[PatchOperation]:
    operations: list[PatchOperation] = []
    current_path: Path | None = None
    expected_old_path: Path | None = None
    current_hunks: list[PatchHunk] = []
    old_parts: list[str] = []
    new_parts: list[str] = []
    hunk_start: int | None = None
    last_line_kind: str | None = None

    for line in patch_text.splitlines(keepends=True):
        stripped = line_stripped(line)
        if is_no_newline_marker(stripped):
            _apply_no_newline_marker(old_parts, new_parts, last_line_kind)
            continue
        if line.startswith("diff ") or line.startswith("index "):
            continue
        if line.startswith("--- "):
            old_path = line[4:].strip()
            if old_path == "/dev/null":
                raise PatchFormatError(
                    "Unified diff add/delete/rename operations are not supported."
                )
            if old_path.startswith("a/"):
                old_path = old_path[2:]
            expected_old_path = resolve_path(old_path)
            continue
        if line.startswith("+++ "):
            if current_path is not None:
                if old_parts or new_parts:
                    current_hunks.append(
                        PatchHunk("".join(old_parts), "".join(new_parts), old_start=hunk_start)
                    )
                if current_hunks:
                    operations.append(
                        PatchOperation(
                            kind="update",
                            source_path=current_path,
                            destination_path=current_path,
                            hunks=current_hunks,
                        )
                    )
            path = line[4:].strip()
            if path == "/dev/null":
                raise PatchFormatError(
                    "Unified diff add/delete/rename operations are not supported."
                )
            if path.startswith("b/"):
                path = path[2:]
            current_path = resolve_path(path)
            if expected_old_path is not None and expected_old_path != current_path:
                raise PatchFormatError(
                    "Unified diff rename/add/delete operations are not supported."
                )
            current_hunks = []
            old_parts = []
            new_parts = []
            hunk_start = None
            last_line_kind = None
            expected_old_path = None
            continue
        if (
            line.startswith("rename ")
            or line.startswith("new file mode")
            or line.startswith("deleted file mode")
        ):
            raise PatchFormatError("Unified diff rename/add/delete metadata is not supported.")
        if line.startswith("@@"):
            if current_path is None:
                raise PatchFormatError("Unified diff hunk is missing a target file.")
            if old_parts or new_parts:
                current_hunks.append(
                    PatchHunk("".join(old_parts), "".join(new_parts), old_start=hunk_start)
                )
            match = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if match is None:
                raise PatchFormatError("Unsupported unified diff hunk header.")
            hunk_start = int(match.group(1))
            old_parts = []
            new_parts = []
            last_line_kind = None
            continue
        if current_path is None:
            continue
        if line.startswith("-"):
            old_parts.append(line[1:])
            last_line_kind = "-"
        elif line.startswith("+"):
            new_parts.append(line[1:])
            last_line_kind = "+"
        elif line.startswith(" "):
            content = line[1:]
            old_parts.append(content)
            new_parts.append(content)
            last_line_kind = " "
        else:
            raise PatchFormatError(f"Unsupported unified diff line: {stripped or '<blank>'}")

    if current_path is not None:
        if old_parts or new_parts:
            current_hunks.append(
                PatchHunk("".join(old_parts), "".join(new_parts), old_start=hunk_start)
            )
        if current_hunks:
            operations.append(
                PatchOperation(
                    kind="update",
                    source_path=current_path,
                    destination_path=current_path,
                    hunks=current_hunks,
                )
            )

    if not operations:
        raise PatchFormatError("Patch did not contain any supported file operations.")
    return operations
