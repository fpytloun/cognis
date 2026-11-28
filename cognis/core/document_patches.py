"""Atomic, literal document edits over an authorized immutable base."""

from __future__ import annotations

import asyncio
import json as stdlib_json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonpatch
from jsonpointer import JsonPointerException

from cognis import json_codec as json
from cognis.core.artifact_revisions import (
    ARTIFACT_WRITE_MAX_BYTES,
    ContentActor,
    authorize_artifact_revision_target,
    is_json_mime_type,
)
from cognis.core.content_refs import (
    authorize_supersedes_target,
    deliverable_authoring_source,
    get_deliverable_ref_unscoped,
)
from cognis.models.deliverable import ArtifactRevisionError
from cognis.text_patches import parse_patch_operations


def _check_json_budget(value: Any) -> None:
    size = 0
    encoder = stdlib_json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    for chunk in encoder.iterencode(value):
        if len(chunk) > ARTIFACT_WRITE_MAX_BYTES:
            raise ValueError(
                "Patch exceeds the inline document byte budget; edit and publish a file instead."
            )
        size += len(chunk.encode("utf-8"))
        if size > ARTIFACT_WRITE_MAX_BYTES:
            raise ValueError(
                "Patch exceeds the inline document byte budget; edit and publish a file instead."
            )


def _patch_json(content: bytes, patch: list[Any]) -> bytes:
    document = json.loads(content.decode("utf-8"))
    try:
        _check_json_budget(document)
    except ValueError as exc:
        raise ArtifactRevisionError("invalid_patch", str(exc), path="$.patch") from exc
    for index, operation in enumerate(patch):
        try:
            _check_json_budget(operation)
            # Each accepted document and operation is <= the inline budget.
            # One copy can at most duplicate that bounded document; reject
            # growth before another copy can amplify it again.
            document = jsonpatch.apply_patch(document, [operation], in_place=True)
            _check_json_budget(document)
        except (
            jsonpatch.JsonPatchException,
            JsonPointerException,
            TypeError,
            KeyError,
            ValueError,
        ) as exc:
            raise ArtifactRevisionError("patch_failed", str(exc), path=f"$.patch[{index}]") from exc
    return json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _string_leaves(document: Any) -> Iterator[str]:
    if isinstance(document, str):
        yield document
    elif isinstance(document, list):
        for value in document:
            yield from _string_leaves(value)
    elif isinstance(document, dict):
        for value in document.values():
            yield from _string_leaves(value)


def _replace_strings(document: Any, old: str, new: str) -> Any:
    if isinstance(document, str):
        return document.replace(old, new)
    if isinstance(document, list):
        return [_replace_strings(value, old, new) for value in document]
    if isinstance(document, dict):
        return {key: _replace_strings(value, old, new) for key, value in document.items()}
    return document


def _patch_literals(content: bytes, edits: list[Any], field: str, *, json_document: bool) -> bytes:
    text = content.decode("utf-8", errors="strict")
    document = json.loads(text) if json_document else text
    for index, edit in enumerate(edits):
        path = f"{field}[{index}]"
        if not isinstance(edit, dict):
            raise ArtifactRevisionError("invalid_patch", "Edit must be an object.", path=path)
        old, new = edit.get("old_string"), edit.get("new_string")
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ArtifactRevisionError(
                "invalid_patch",
                "Edit requires non-empty old_string and string new_string.",
                path=path,
            )
        count = sum(value.count(old) for value in _string_leaves(document))
        if count == 0 or (count > 1 and edit.get("replace_all") is not True):
            raise ArtifactRevisionError(
                "patch_failed",
                "Literal match is missing or ambiguous; use replace_all for all matches.",
                path=path,
            )
        replacements = count if edit.get("replace_all") is True else 1
        # JSON escaping is additive for string substrings, so account for it
        # before allocating replacements, including quotes and control characters.
        old_size = len(json.dumps(old, ensure_ascii=False).encode()) - 2
        new_size = len(json.dumps(new, ensure_ascii=False).encode()) - 2
        projected = len(text.encode()) + replacements * (
            new_size - old_size if json_document else len(new.encode()) - len(old.encode())
        )
        if projected > ARTIFACT_WRITE_MAX_BYTES:
            raise ArtifactRevisionError(
                "patch_failed", "Edit exceeds the inline document byte budget.", path=path
            )
        document = _replace_strings(document, old, new)
        text = (
            json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if json_document
            else document
        )
    return text.encode("utf-8")


def _patch_diff(content: bytes, patch: str) -> bytes:
    operations = parse_patch_operations(patch, Path)
    if len(operations) != 1 or operations[0].kind != "update":
        raise ValueError(
            "Use exactly one update operation; add, delete and move are not supported."
        )
    # Document identity comes from supersedes, never the path in the patch.
    lines = content.decode("utf-8").splitlines(keepends=True)
    offset, cursor = 0, 0
    newline = "\r\n" if b"\r\n" in content else "\n"
    for hunk in operations[0].hunks:
        old = hunk.old_text.replace("\r\n", "\n").replace("\n", newline).splitlines(keepends=True)
        new = hunk.new_text.replace("\r\n", "\n").replace("\n", newline).splitlines(keepends=True)
        if hunk.old_start is not None:
            start = hunk.old_start - (1 if old else 0) + offset
            if start < 0 or start > len(lines) or lines[start : start + len(old)] != old:
                raise ValueError("Unified diff hunk did not match at the expected location.")
        else:
            if hunk.change_context is not None:
                context = hunk.change_context.rstrip("\r\n")
                found = next(
                    (i for i in range(cursor, len(lines)) if lines[i].rstrip("\r\n") == context),
                    None,
                )
                if found is None:
                    raise ValueError("Patch context did not match the document.")
                cursor = found + 1
            start = (
                next(
                    (
                        i
                        for i in range(cursor, len(lines) - len(old) + 1)
                        if (
                            lines[i : i + len(old)] == old
                            or (
                                i + len(old) == len(lines)
                                and lines[i:-1] == old[:-1]
                                and lines[-1] == old[-1].rstrip("\r\n")
                            )
                        )
                        and (not hunk.is_end_of_file or i + len(old) == len(lines))
                    ),
                    -1,
                )
                if old
                else len(lines)
            )
            if start < 0:
                raise ValueError("Patch hunk did not match the document.")
            if start + len(old) == len(lines) and lines and not lines[-1].endswith(("\n", "\r")):
                # Envelope line terminators need not exist at the source's EOF.
                if old:
                    old[-1] = old[-1].rstrip("\r\n")
                if new:
                    new[-1] = new[-1].removesuffix(newline)
                if not old and new:
                    lines[-1] += newline
        projected = (
            sum(len(line.encode()) for line in lines)
            + len("".join(new).encode())
            - len("".join(old).encode())
        )
        if projected > ARTIFACT_WRITE_MAX_BYTES:
            raise ValueError("Patch exceeds the inline document byte budget.")
        lines[start : start + len(old)] = new
        offset += len(new) - len(old)
        cursor = start + len(new)
    return "".join(lines).encode()


def apply_document_patch(content: bytes, mime_type: str, arguments: dict[str, Any]) -> bytes:
    """Dispatch all supported patch forms over a private copy of the content."""
    json_document = is_json_mime_type(mime_type)
    forms = (
        "JSON documents accept edits on string values or an RFC 6902 JSON Patch array."
        if json_document
        else "Text documents accept literal edits or a patch string with an apply_patch envelope "
        "or unified-diff update."
    )
    field = "$.edits" if "edits" in arguments else "$.patch"
    try:
        if "edits" in arguments and "patch" in arguments:
            raise ValueError("Supply edits or patch, not both.")
        if "content" in arguments:
            raise ValueError("Patch excludes content.")
        if len(content) > ARTIFACT_WRITE_MAX_BYTES:
            raise ValueError("Base exceeds the inline patch byte budget.")
        if not json_document and not mime_type.startswith("text/"):
            raise ValueError("Patches require JSON or text content.")
        patch = arguments.get("patch")
        edits = arguments.get("edits")
        if isinstance(patch, dict) and "edits" in patch:
            edits = patch["edits"]
            field = "$.patch.edits"
        if field.endswith("edits"):
            if not isinstance(edits, list) or not 1 <= len(edits) <= 100:
                raise ValueError("Use 1–100 literal edits.")
            return _patch_literals(content, edits, field, json_document=json_document)
        if json_document:
            if not isinstance(patch, list) or not 1 <= len(patch) <= 100:
                raise ValueError("Use 1–100 JSON operations, or edits to change prose.")
            return _patch_json(content, patch)
        if not isinstance(patch, str):
            raise ValueError("JSON Patch arrays cannot update text documents.")
        return _patch_diff(content, patch)
    except ArtifactRevisionError as exc:
        raise ArtifactRevisionError(exc.code, f"{exc} {forms}", path=exc.path) from exc
    except ValueError as exc:
        raise ArtifactRevisionError("invalid_patch", f"{exc} {forms}", path=field) from exc


async def patch_document_source(
    *,
    session_factory: Any,
    artifact_store: Any,
    actor: ContentActor,
    supersedes: str,
    arguments: dict[str, Any],
) -> tuple[bytes, str, str]:
    """Apply all operations to a copy; the caller persists once under base CAS."""
    async with session_factory() as db:
        if supersedes.startswith("dlv_"):
            await authorize_supersedes_target(
                db,
                supersedes,
                user_email=actor.user_email,
                accessor_conversation_id=actor.conversation_id,
                accessor_agent_id=actor.agent_id,
                accessor_session_id=actor.session_id,
            )
            ref = await get_deliverable_ref_unscoped(db, artifact_store, supersedes)
            if ref is None:
                raise ArtifactRevisionError("supersedes_not_found", "Base revision is unavailable.")
            source = deliverable_authoring_source(ref)
            content, filename, mime_type = source.content_bytes, source.filename, source.mime_type
            record = None
        else:
            record = await authorize_artifact_revision_target(db, actor, supersedes)
    if record is not None:
        content, mime_type = await artifact_store.async_load(
            record.namespace, record.object_id, record.filename
        )
        filename = record.filename
        if record.content_hash:
            import hashlib

            if hashlib.sha256(content).hexdigest() != record.content_hash:
                raise ArtifactRevisionError(
                    "artifact_integrity_error", "Base content digest mismatch."
                )
    return (
        await asyncio.to_thread(apply_document_patch, content, mime_type, arguments),
        filename,
        mime_type,
    )
