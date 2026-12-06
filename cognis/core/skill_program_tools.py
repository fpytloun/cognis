"""Run skill program tools (``<name>.cognis.py``) in the governed program runtime.

A program tool is an ordinary skill tool for admission, permissions and
Intaris. Its body runs like a workflow program: the controller reads the tool
file, its helper modules and its text assets from the pinned skill version and
sends them with the call to the executor's ``python_execute`` handler, which
runs them in a fresh kernel and returns exactly one emitted value.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from cognis.guardrails_redaction import redact_secret_values
from cognis.models.skill import (
    PROGRAM_RECIPE_MODE,
    SkillProgramSpec,
    SkillProgramToolSelector,
    SkillToolRecipe,
)
from cognis.models.tool import ToolCall, ToolDefinition, ToolResult, stable_tool_id

SKILL_PROGRAM_SCOPE_PREFIX = "skill-tool:"
# Runtime metadata key the agent loop fills for the router's dispatch.
SKILL_PROGRAM_DISPATCH_KEY = "skill_program"
_MCP_SOURCE_TYPES = frozenset({"local_mcp", "intaris_mcp"})
_SOURCE_CACHE_BYTES = 32 * 1024 * 1024
_STDOUT_ON_ERROR_CHARS = 4000


class SkillProgramUnavailable(Exception):
    """A program tool call that was refused before dispatch (known outcome)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

    def result(self) -> ToolResult:
        """Return the synthetic, not-dispatched error result."""
        return ToolResult(
            output=json.dumps({"status": "error", "code": self.code, "message": str(self)}),
            is_error=True,
            metadata={
                "code": self.code,
                "outcome_certainty": "known",
                "execution_state": "not_dispatched",
            },
        )


@dataclass(frozen=True, slots=True)
class SkillProgramSource:
    """Version-pinned, hash-verified sources of one program tool."""

    code: str
    modules: list[dict[str, str]]
    assets: dict[str, str]
    program_digest: str


class _SourceCache:
    """Process-local LRU of verified asset text, keyed by content hash."""

    def __init__(self, limit_bytes: int) -> None:
        self._items: OrderedDict[str, str] = OrderedDict()
        self._bytes = 0
        self._limit = limit_bytes

    def get(self, content_hash: str) -> str | None:
        value = self._items.get(content_hash)
        if value is not None:
            self._items.move_to_end(content_hash)
        return value

    def put(self, content_hash: str, value: str) -> None:
        if content_hash in self._items:
            return
        self._items[content_hash] = value
        self._bytes += len(value)
        while self._bytes > self._limit and self._items:
            _, evicted = self._items.popitem(last=False)
            self._bytes -= len(evicted)


_CACHE = _SourceCache(_SOURCE_CACHE_BYTES)


def skill_program_recipe(definition: ToolDefinition | None) -> SkillToolRecipe | None:
    """Return the program recipe of a skill tool definition, if it is a program tool."""
    if definition is None or definition.source.type != "skill":
        return None
    raw = (definition.execution_metadata or {}).get("recipe")
    if not isinstance(raw, dict) or raw.get("mode") != PROGRAM_RECIPE_MODE:
        return None
    return SkillToolRecipe.model_validate(raw)


def is_skill_program_tool(definition: ToolDefinition | None) -> bool:
    """Whether a definition is a skill program tool."""
    return skill_program_recipe(definition) is not None


def program_digest(recipe: SkillToolRecipe) -> str:
    """Digest of the tool file and its helper modules, in order."""
    spec = _spec(recipe)
    payload = [{"file": recipe.entry, "hash": spec.file_hash}] + [
        {"module": module.name, "file": module.filename, "hash": module.content_hash}
        for module in spec.modules
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _spec(recipe: SkillToolRecipe) -> SkillProgramSpec:
    assert recipe.program is not None
    return recipe.program


async def load_skill_program_source(
    session_factory: Any,
    artifact_store: Any,
    *,
    skill_id: str,
    version_id: str | None,
    recipe: SkillToolRecipe,
) -> SkillProgramSource:
    """Read the tool file, helper modules and listed assets of the pinned version."""
    from cognis.store.queries import get_skill_version
    from cognis.tools.skill_service import load_skill_asset_refs

    if session_factory is None or artifact_store is None or not version_id:
        raise SkillProgramUnavailable(
            "skill_program_source_unavailable", "The program tool's skill version is unavailable."
        )
    async with session_factory() as db:
        version = await get_skill_version(db, version_id)
        if version is None or version.skill_id != skill_id:
            raise SkillProgramUnavailable(
                "skill_program_source_unavailable",
                "The program tool's skill version is no longer available.",
            )
        refs = {ref.filename: ref for ref in await load_skill_asset_refs(db, version)}
    spec = _spec(recipe)

    async def read(filename: str, expected_hash: str | None) -> str:
        ref = refs.get(filename)
        if ref is None or (expected_hash is not None and ref.content_hash != expected_hash):
            raise SkillProgramUnavailable(
                "skill_program_source_mismatch",
                f"Skill asset {filename} does not match the published program tool.",
            )
        cached = _CACHE.get(ref.content_hash)
        if cached is not None:
            return cached
        content, _ = await artifact_store.async_load(
            ref.artifact_namespace, ref.artifact_object_id, ref.filename
        )
        if hashlib.sha256(content).hexdigest() != ref.content_hash:
            raise SkillProgramUnavailable(
                "skill_program_source_mismatch",
                f"Skill asset {filename} does not match its published hash.",
            )
        text = bytes(content).decode("utf-8")
        _CACHE.put(ref.content_hash, text)
        return text

    code = await read(recipe.entry, spec.file_hash)
    modules = [
        {
            "name": module.name,
            "filename": module.filename,
            "source": await read(module.filename, module.content_hash),
        }
        for module in spec.modules
    ]
    assets = {name: await read(name, None) for name in spec.assets}
    return SkillProgramSource(
        code=code, modules=modules, assets=assets, program_digest=program_digest(recipe)
    )


def resolve_program_allowlist(
    spec: SkillProgramSpec, definitions: list[ToolDefinition]
) -> list[str]:
    """Resolve a tool file's allowlist to tool IDs of the calling turn's inventory.

    Canonical IDs pass through (an ID not in the inventory simply stays out of
    the plan). An MCP selector binds to the caller's tool whose raw name
    matches and whose server name matches the glob; two matches are ambiguous.
    """
    allowed: list[str] = []
    for entry in spec.tools:
        if isinstance(entry, str):
            allowed.append(entry)
            continue
        matches = sorted(
            {
                stable_tool_id(definition)
                for definition in definitions
                if _selector_matches(entry, definition)
            }
        )
        if len(matches) > 1:
            raise SkillProgramUnavailable(
                "program_tool_selector_ambiguous",
                f"MCP tool selector {entry.mcp_tool!r} on server {entry.server!r} matches "
                f"{', '.join(matches)}; narrow the server pattern.",
            )
        allowed.extend(matches)
    return allowed


def _selector_matches(selector: SkillProgramToolSelector, definition: ToolDefinition) -> bool:
    source = definition.source
    if source.type not in _MCP_SOURCE_TYPES:
        return False
    raw_name = source.raw_tool_name or definition.name
    server = source.server_name or source.server_id or ""
    return raw_name == selector.mcp_tool and fnmatch.fnmatchcase(server, selector.server)


def skill_program_dispatch_call(
    call: ToolCall, dispatch: dict[str, Any], secret_env: dict[str, str]
) -> ToolCall:
    """Return the ``python_execute`` call that runs an approved program tool call.

    The program receives its validated arguments plus ``_assets`` as
    ``inputs``. Secrets travel only in ``program_secret_env``, which the
    executor sets in the fresh kernel's environment.
    """
    runtime = {
        key: value
        for key, value in call.runtime_metadata.items()
        if key != SKILL_PROGRAM_DISPATCH_KEY
    }
    arguments: dict[str, Any] = {
        "description": dispatch["description"],
        "code": dispatch["code"],
        "inputs": {**call.arguments, "_assets": dispatch["assets"]},
    }
    if dispatch["limits"]:
        arguments["limits"] = dispatch["limits"]
    runtime["tool_contract_hash"] = dispatch["contract_hash"]
    if dispatch["modules"]:
        runtime["program_modules"] = dispatch["modules"]
    if dispatch["environment"]:
        runtime["program_environment"] = dispatch["environment"]
    if dispatch["requires_python"]:
        runtime["program_requires_python"] = dispatch["requires_python"]
    if secret_env:
        runtime["program_secret_env"] = secret_env
    return call.model_copy(
        update={"name": "python_execute", "arguments": arguments, "runtime_metadata": runtime}
    )


def skill_program_tool_result(result: ToolResult, secrets: list[str] | None = None) -> ToolResult:
    """Turn the program runtime's result into the program tool's own result.

    Success returns the single emitted JSON value. Failures return the
    runtime's error code, message and the beginning of printed output; the
    outcome certainty is the runtime's.
    """
    secrets = secrets or []
    metadata = dict(result.metadata or {})
    program = metadata.get("program")
    if not isinstance(program, dict):
        return result.model_copy(update={"output": redact_secret_values(result.output, secrets)})
    # Only content is redacted: a secret that equals a protocol value such as
    # "unknown" must not change the status or the outcome certainty.
    program = dict(program)
    for field in ("result", "stdout_preview"):
        program[field] = redact_secret_values(program.get(field), secrets)
    if isinstance(program.get("error"), dict):
        program["error"] = {
            **program["error"],
            "bounded_message": redact_secret_values(
                program["error"].get("bounded_message"), secrets
            ),
        }
    metadata["program"] = program
    if program.get("status") == "completed":
        metadata.pop("code", None)
        metadata["outcome_certainty"] = "known"
        return ToolResult(
            output=json.dumps(program.get("result"), ensure_ascii=False),
            is_error=False,
            metadata=metadata,
            attachments=result.attachments,
            duration_ms=result.duration_ms,
        )
    raw_error = program.get("error")
    error: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
    certainty = error.get("outcome_certainty") or metadata.get("outcome_certainty") or "unknown"
    stdout = str(program.get("stdout_preview") or "")
    payload: dict[str, Any] = {
        "status": program.get("status"),
        "code": error.get("code"),
        "message": error.get("bounded_message"),
        "outcome_certainty": certainty,
    }
    if stdout:
        payload["stdout"] = stdout[:_STDOUT_ON_ERROR_CHARS]
    metadata.update(code=error.get("code"), outcome_certainty=certainty)
    if certainty == "unknown":
        metadata["uncertain"] = True
    return ToolResult(
        output=json.dumps(payload, ensure_ascii=False),
        is_error=True,
        metadata=metadata,
        duration_ms=result.duration_ms,
    )


__all__ = [
    "SKILL_PROGRAM_DISPATCH_KEY",
    "SKILL_PROGRAM_SCOPE_PREFIX",
    "SkillProgramSource",
    "SkillProgramUnavailable",
    "is_skill_program_tool",
    "load_skill_program_source",
    "program_digest",
    "resolve_program_allowlist",
    "skill_program_dispatch_call",
    "skill_program_recipe",
    "skill_program_tool_result",
]
