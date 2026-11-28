"""Project-context helpers for dynamically loaded instruction files."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any

from cognis import json_codec as json

PROJECT_INSTRUCTIONS_DYNAMIC_SOURCE = "project_instructions_dynamic"
PROJECT_METADATA_DYNAMIC_SOURCE = "project_metadata_dynamic"
PROJECT_CONTEXT_EXPOSURE_SOURCE = "project_context_exposure"
PROJECT_CONTEXT_STATUS_LOADED = "loaded"
PROJECT_CONTEXT_STATUS_MISSING = "missing"
INTERNAL_PROJECT_CONTEXT_PROBE_TOOL = "_project_context_probe"

# How an exposure presents its instructions. Absent on entries recorded before
# deduplication existed; those are full exposures.
PROJECT_EXPOSURE_FULL = "full"
PROJECT_EXPOSURE_REFERENCE = "reference"

_INSTRUCTIONS_OPEN = "\n<project_instructions>\n"
_INSTRUCTIONS_CLOSE = "\n</project_instructions>"


@dataclass(slots=True)
class ProjectContextEntry:
    """Frozen project instruction state scoped to a single Cognis session."""

    project_root: str
    status: str = PROJECT_CONTEXT_STATUS_LOADED
    source_path: str | None = None
    content: str | None = None
    content_hash: str | None = None
    working_directory: str | None = None
    seq: int = 0
    repo_identity: str | None = None
    instructions_hash: str | None = None
    exposure_kind: str | None = None
    base_root: str | None = None
    # Turn of the discovery event that loaded this content.
    turn_id: str | None = None


def project_exposure_metadata(entry: ProjectContextEntry) -> dict[str, Any]:
    """Return the content-free exposure fields recorded with a project notice."""

    fields = {
        "project_repo_identity": entry.repo_identity,
        "project_instructions_hash": entry.instructions_hash,
        "project_exposure_kind": entry.exposure_kind,
        "project_base_root": entry.base_root,
    }
    return {key: value for key, value in fields.items() if value is not None}


def project_context_exposure_message(
    content: str, *, exposure_metadata: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build a live notice with the same canonical role as its durable replay."""
    message: dict[str, Any] = {
        "role": "system",
        "content": content,
        "_project_context": True,
        "_audit_source": PROJECT_CONTEXT_EXPOSURE_SOURCE,
        "_audit_role": "developer",
    }
    if exposure_metadata:
        message["_audit_metadata"] = dict(exposure_metadata)
    return message


@dataclass(slots=True)
class ProjectMetadataEntry:
    """Frozen DB project metadata state scoped to a single Cognis session."""

    project_id: str
    project_name: str
    project_root: str | None = None
    source_id: str | None = None
    content: str | None = None
    content_hash: str | None = None
    working_directory: str | None = None
    seq: int = 0


def normalize_project_path(path: str | None) -> str | None:
    """Return a stable absolute path string or ``None`` when unavailable."""

    if not isinstance(path, str) or not path.strip():
        return None
    try:
        return os.path.realpath(os.path.expanduser(os.path.expandvars(path)))
    except OSError:
        return None


def build_project_instruction_message(
    *,
    project_root: str,
    source_path: str,
    content: str,
    working_directory: str | None = None,
) -> str:
    """Render the protected instruction message shown to the model."""

    lines = [
        f"Instructions for project at {project_root} loaded from {source_path}.",
        f"Project root: {project_root}",
    ]
    if working_directory:
        lines.append(f"Effective working directory: {working_directory}")
    lines.extend(["", "<project_instructions>", content, "</project_instructions>"])
    return "\n".join(lines)


def project_instruction_hash(content: str) -> str:
    """Return the stable content hash for one instruction payload."""

    return sha256(content.encode("utf-8")).hexdigest()


def instruction_body(message: str) -> str | None:
    """Return the instruction file text inside a full exposure's tags."""

    start = message.find(_INSTRUCTIONS_OPEN)
    end = message.rfind(_INSTRUCTIONS_CLOSE)
    if start < 0 or end < start:
        return None
    return message[start + len(_INSTRUCTIONS_OPEN) : end]


def _exposure_header(entry: ProjectContextEntry) -> list[str]:
    lines = [
        f"Instructions for project at {entry.project_root} loaded from {entry.source_path}.",
        f"Project root: {entry.project_root}",
    ]
    if entry.working_directory:
        lines.append(f"Effective working directory: {entry.working_directory}")
    return lines


def build_project_reference_message(
    entry: ProjectContextEntry, *, base_root: str, same_repository: bool
) -> str:
    """Render a notice for instructions identical to an earlier full exposure."""

    scope = " (same repository)" if same_repository else ""
    return "\n".join(
        [
            *_exposure_header(entry),
            "",
            f"These instructions are identical to those loaded for {base_root}{scope}. "
            "Follow them for this project too.",
        ]
    )


def deduplicate_project_context(
    entry: ProjectContextEntry, loaded: list[ProjectContextEntry]
) -> ProjectContextEntry:
    """Expose instructions identical to a visible full exposure as a reference.

    ``entry`` carries a full rendered exposure and ``loaded`` the exposures the
    model can still see. The base is the latest visible full exposure of the
    same repository (or, without a repository identity, of any root) with the
    same instruction text. Everything else stays a full exposure.
    """

    body = instruction_body(entry.content or "")
    if body is None:
        return replace(entry, exposure_kind=PROJECT_EXPOSURE_FULL)
    full = replace(
        entry,
        instructions_hash=project_instruction_hash(body),
        exposure_kind=PROJECT_EXPOSURE_FULL,
    )
    bases = [
        candidate
        for candidate in sorted(loaded, key=lambda item: item.seq)
        if candidate.status == PROJECT_CONTEXT_STATUS_LOADED
        and candidate.project_root != entry.project_root
        and candidate.exposure_kind == PROJECT_EXPOSURE_FULL
        and candidate.repo_identity == entry.repo_identity
        and candidate.instructions_hash == full.instructions_hash
    ]
    if not bases:
        return full
    base = bases[-1]
    content = build_project_reference_message(
        entry, base_root=base.project_root, same_repository=entry.repo_identity is not None
    )
    return replace(
        full,
        content=content,
        content_hash=project_instruction_hash(content),
        exposure_kind=PROJECT_EXPOSURE_REFERENCE,
        base_root=base.project_root,
    )


def project_metadata_hash(content: str) -> str:
    """Return the stable content hash for one DB project metadata payload."""

    return sha256(content.encode("utf-8")).hexdigest()


def project_context_event_data(
    entry: ProjectContextEntry,
    *,
    turn_id: str | None,
) -> dict[str, Any]:
    """Build the persisted Intaris event payload for a loaded project context."""

    if entry.status != PROJECT_CONTEXT_STATUS_LOADED or not entry.content or not entry.source_path:
        raise ValueError("Only loaded project contexts can be persisted as events")
    return {
        "role": "developer",
        "content": entry.content,
        "content_type": "text",
        "source": PROJECT_INSTRUCTIONS_DYNAMIC_SOURCE,
        "turn_id": turn_id,
        "project_root": entry.project_root,
        "source_path": entry.source_path,
        "working_directory": entry.working_directory,
        "content_hash": entry.content_hash,
        **{
            key: value
            for key, value in {
                "repo_identity": entry.repo_identity,
                "instructions_hash": entry.instructions_hash,
                "exposure_kind": entry.exposure_kind,
                "base_root": entry.base_root,
            }.items()
            if value is not None
        },
        "hash": sha256(
            json.dumps(
                {
                    "role": "developer",
                    "content": entry.content,
                    "source": PROJECT_INSTRUCTIONS_DYNAMIC_SOURCE,
                    "project_root": entry.project_root,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest(),
    }


def project_context_from_event_data(
    data: dict[str, Any], *, seq: int
) -> ProjectContextEntry | None:
    """Parse a persisted project-context event back into cache state."""

    if data.get("source") != PROJECT_INSTRUCTIONS_DYNAMIC_SOURCE:
        return None
    project_root = normalize_project_path(data.get("project_root"))
    source_path = normalize_project_path(data.get("source_path"))
    content = data.get("content")
    status = data.get("status") or PROJECT_CONTEXT_STATUS_LOADED
    if project_root is None or not isinstance(content, str) or not content.strip():
        return None
    # An unknown kind (for example a section delta recorded by a build that had
    # it) is not loaded, so the next access exposes the full file again.
    if data.get("exposure_kind") not in (None, PROJECT_EXPOSURE_FULL, PROJECT_EXPOSURE_REFERENCE):
        return None
    return ProjectContextEntry(
        project_root=project_root,
        status=str(status),
        source_path=source_path,
        content=content,
        content_hash=(
            str(data.get("content_hash"))
            if isinstance(data.get("content_hash"), str)
            else project_instruction_hash(content)
        ),
        working_directory=normalize_project_path(data.get("working_directory")),
        seq=seq,
        repo_identity=_optional_str(data.get("repo_identity")),
        instructions_hash=_optional_str(data.get("instructions_hash")),
        exposure_kind=_optional_str(data.get("exposure_kind")),
        base_root=normalize_project_path(data.get("base_root")),
        turn_id=_optional_str(data.get("turn_id")),
    )


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def project_metadata_event_data(
    entry: ProjectMetadataEntry,
    *,
    turn_id: str | None,
) -> dict[str, Any]:
    """Build the persisted Intaris event payload for loaded DB project metadata."""

    if not entry.content:
        raise ValueError("Only loaded project metadata can be persisted as events")
    return {
        "role": "developer",
        "content": entry.content,
        "content_type": "text",
        "source": PROJECT_METADATA_DYNAMIC_SOURCE,
        "turn_id": turn_id,
        "project_id": entry.project_id,
        "project_name": entry.project_name,
        "project_root": entry.project_root,
        "source_id": entry.source_id,
        "working_directory": entry.working_directory,
        "content_hash": entry.content_hash,
        "hash": sha256(
            json.dumps(
                {
                    "role": "developer",
                    "content": entry.content,
                    "source": PROJECT_METADATA_DYNAMIC_SOURCE,
                    "project_id": entry.project_id,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest(),
    }


def project_metadata_from_event_data(
    data: dict[str, Any], *, seq: int
) -> ProjectMetadataEntry | None:
    """Parse a persisted DB project-metadata event back into cache state."""

    if data.get("source") != PROJECT_METADATA_DYNAMIC_SOURCE:
        return None
    project_id = data.get("project_id")
    project_name = data.get("project_name")
    content = data.get("content")
    if not isinstance(project_id, str) or not project_id.strip():
        return None
    if not isinstance(project_name, str) or not project_name.strip():
        return None
    if not isinstance(content, str) or not content.strip():
        return None
    return ProjectMetadataEntry(
        project_id=project_id,
        project_name=project_name,
        project_root=normalize_project_path(data.get("project_root")),
        source_id=str(data.get("source_id")) if isinstance(data.get("source_id"), str) else None,
        content=content,
        content_hash=(
            str(data.get("content_hash"))
            if isinstance(data.get("content_hash"), str)
            else project_metadata_hash(content)
        ),
        working_directory=normalize_project_path(data.get("working_directory")),
        seq=seq,
    )
