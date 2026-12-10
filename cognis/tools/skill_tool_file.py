"""Parse and validate Cognis-native tool files (``<name>.cognis.py``).

A tool file is a Python program with two PEP 723 comment blocks: the standard
``script`` block (``dependencies``, ``requires-python``) and a ``cognis-tool``
block whose TOML declares the tool's contract. The skill parser derives one
``SkillToolSpec`` per file on every version write; nothing here executes code.
"""

from __future__ import annotations

import ast
import hashlib
import json
import posixpath
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from jsonschema.exceptions import SchemaError
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator

from cognis.json_schema import offline_draft202012_validator
from cognis.models.skill import (
    PROGRAM_RECIPE_MODE,
    SKILL_TOOL_FILE_SUFFIX,
    SkillProgramCredential,
    SkillProgramModule,
    SkillProgramSpec,
    SkillProgramToolSelector,
    SkillToolRecipe,
    SkillToolSpec,
)
from cognis.tools.executor.definitions import PYTHON_EXECUTE_MAX_WALL_SECONDS

TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_TOOL_FILE_BYTES = 256 * 1024
MAX_MODULE_BYTES = 1024 * 1024
MAX_ASSET_BYTES = 1024 * 1024
# The program runtime's own ceilings; a header may lower them, never raise them.
MAX_WALL_SECONDS = PYTHON_EXECUTE_MAX_WALL_SECONDS
MAX_CALLS = 200
MAX_CONCURRENCY = 4
MAX_OUTPUT_BYTES = 1024 * 1024
DEFAULT_WALL_SECONDS = 120

# PEP 723: https://packaging.python.org/en/latest/specifications/inline-script-metadata/
_BLOCK = re.compile(r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$")
_OPENER = re.compile(r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$")
_TOML_POSITION = re.compile(r"\(at line (\d+), column \d+\)")
_HOST = re.compile(r"^(\*\.)?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*(:\d{1,5})?$")
_RESERVED_ENV = frozenset(
    {"PATH", "HOME", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "LD_PRELOAD", "LD_LIBRARY_PATH"}
)


class SkillToolFileError(ValueError):
    """A tool file that cannot be published, with its file and line."""

    def __init__(self, filename: str, line: int, reason: str) -> None:
        super().__init__(f"{filename}:{line}: {reason}")
        self.filename = filename
        self.line = line
        self.reason = reason


class _Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wall_seconds: int | None = Field(default=None, ge=1, le=MAX_WALL_SECONDS)
    max_calls: int | None = Field(default=None, ge=1, le=MAX_CALLS)
    concurrency: int | None = Field(default=None, ge=1, le=MAX_CONCURRENCY)
    output_bytes: int | None = Field(default=None, ge=1, le=MAX_OUTPUT_BYTES)


class _Header(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=8192)
    side_effects: StrictBool = False
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    output_schema: dict[str, Any] | None = None
    tools: list[str | SkillProgramToolSelector] = Field(default_factory=list)
    assets: list[str] = Field(default_factory=list)
    credentials: list[SkillProgramCredential] = Field(default_factory=list)
    network: list[str] = Field(default_factory=list)
    limits: _Limits = Field(default_factory=_Limits)

    @field_validator("description")
    @classmethod
    def _strip_description(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("description must not be empty")
        return value.strip()


@dataclass(slots=True)
class _Block:
    kind: str
    line: int
    text: str


@dataclass(slots=True)
class _Resolution:
    """Helper modules and dependencies reached from one tool file."""

    modules: dict[str, SkillProgramModule] = field(default_factory=dict)
    dependencies: set[str] = field(default_factory=set)
    python: SpecifierSet = field(default_factory=SpecifierSet)
    module_bytes: int = 0


def is_tool_file(filename: str) -> bool:
    """Return whether a skill asset is a Cognis-native tool file."""
    return filename.endswith(SKILL_TOOL_FILE_SUFFIX)


def tool_name_for(filename: str) -> str:
    """Return the tool name a tool file declares: its stem without ``.cognis.py``."""
    return posixpath.basename(filename)[: -len(SKILL_TOOL_FILE_SUFFIX)]


def derive_program_tool_specs(
    files: Mapping[str, bytes | None],
    *,
    reserved_names: set[str] | frozenset[str] = frozenset(),
) -> list[SkillToolSpec]:
    """Derive one program tool spec per ``.cognis.py`` file of a skill version.

    ``files`` maps every asset filename of the version to its bytes, or to
    ``None`` when the asset was not loaded (binary or larger than a text
    input may be). ``reserved_names`` are the version's authored tool names.
    Raises ``SkillToolFileError`` for the first invalid file.
    """
    specs: list[SkillToolSpec] = []
    seen: dict[str, str] = {}
    for filename in sorted(name for name in files if is_tool_file(name)):
        name = tool_name_for(filename)
        if not TOOL_NAME_PATTERN.fullmatch(name):
            raise SkillToolFileError(
                filename, 1, "the tool name (file name stem) must match ^[a-z][a-z0-9_]{0,63}$"
            )
        if name in seen:
            raise SkillToolFileError(
                filename, 1, f"tool name '{name}' is also declared by {seen[name]}"
            )
        if name in reserved_names:
            raise SkillToolFileError(
                filename, 1, f"tool name '{name}' clashes with a tool declared in the skill"
            )
        seen[name] = filename
        specs.append(_parse_tool_file(filename, files))
    return specs


def _decode(filename: str, content: bytes | None, *, limit: int, what: str) -> str:
    if content is None:
        raise SkillToolFileError(filename, 1, f"{what} is not a loadable text file")
    if len(content) > limit:
        raise SkillToolFileError(filename, 1, f"{what} exceeds {limit} bytes")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillToolFileError(filename, 1, f"{what} is not UTF-8 text") from exc
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _blocks(filename: str, source: str) -> list[_Block]:
    blocks: list[_Block] = []
    matches = list(_BLOCK.finditer(source))
    for match in matches:
        lines = match.group("content").splitlines()
        for offset, line in enumerate(lines, start=1):
            if line.startswith("# /// "):
                # PEP 723 ends a block at the last "# ///" of a comment run.
                raise SkillToolFileError(
                    filename,
                    source.count("\n", 0, match.start()) + 1 + offset,
                    "comment blocks must be separated by an empty line",
                )
        text = "\n".join(line[2:] if line.startswith("# ") else line[1:] for line in lines)
        blocks.append(
            _Block(
                kind=match.group("type"),
                line=source.count("\n", 0, match.start()) + 1,
                text=text,
            )
        )
    starts = {match.start() for match in matches}
    for opener in _OPENER.finditer(source):
        if opener.start() not in starts:
            # Without its closing line a block would be silently ignored.
            raise SkillToolFileError(
                filename,
                source.count("\n", 0, opener.start()) + 1,
                f"the {opener.group('type')} block has no closing '# ///' line",
            )
    return blocks


def _toml(filename: str, block: _Block) -> dict[str, Any]:
    try:
        return tomllib.loads(block.text)
    except tomllib.TOMLDecodeError as exc:
        message = str(exc)
        position = _TOML_POSITION.search(message)
        line = block.line + int(position.group(1)) if position else block.line
        reason = _TOML_POSITION.sub("", message).strip()
        raise SkillToolFileError(
            filename, line, f"invalid TOML in the {block.kind} block: {reason}"
        ) from exc


def _script_metadata(filename: str, block: _Block | None) -> tuple[set[str], SpecifierSet]:
    if block is None:
        return set(), SpecifierSet()
    metadata = _toml(filename, block)
    unknown = set(metadata) - {"dependencies", "requires-python", "tool"}
    if unknown:
        raise SkillToolFileError(
            filename, block.line, f"unknown script block keys: {', '.join(sorted(unknown))}"
        )
    raw = metadata.get("dependencies", [])
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise SkillToolFileError(filename, block.line, "dependencies must be a list of strings")
    dependencies: set[str] = set()
    for item in raw:
        try:
            dependencies.add(str(Requirement(item)))
        except InvalidRequirement as exc:
            raise SkillToolFileError(
                filename, block.line, f"invalid requirement {item!r}: {exc}"
            ) from exc
    python = SpecifierSet()
    constraint = metadata.get("requires-python")
    if constraint is not None:
        if not isinstance(constraint, str):
            raise SkillToolFileError(filename, block.line, "requires-python must be a string")
        try:
            python = SpecifierSet(constraint)
        except InvalidSpecifier as exc:
            raise SkillToolFileError(
                filename, block.line, f"invalid requires-python {constraint!r}"
            ) from exc
    return dependencies, python


def _validate_schema(filename: str, line: int, label: str, schema: dict[str, Any]) -> None:
    try:
        offline_draft202012_validator(schema).check_schema(schema)
    except SchemaError as exc:
        raise SkillToolFileError(
            filename, line, f"{label} is not a valid JSON Schema 2020-12: {exc.message}"
        ) from exc


def _key_line(block: _Block, key: str) -> int:
    """Return the file line that declares a header key, or the block's first line."""
    pattern = re.compile(rf"^\s*(\[{re.escape(key)}[.\]]|{re.escape(key)}\s*[.=])")
    for offset, line in enumerate(block.text.splitlines(), start=1):
        if pattern.match(line):
            return block.line + offset
    return block.line


def _header(filename: str, block: _Block) -> _Header:
    data = _toml(filename, block)
    try:
        header = _Header.model_validate(data)
    except ValidationError as exc:
        error = exc.errors()[0]
        location = ".".join(str(part) for part in error["loc"]) or "header"
        line = _key_line(block, str(error["loc"][0])) if error["loc"] else block.line
        raise SkillToolFileError(
            filename, line, f"cognis-tool block: {location}: {error['msg']}"
        ) from exc
    parameters_line = _key_line(block, "parameters")
    if header.parameters.get("type") != "object":
        raise SkillToolFileError(filename, parameters_line, "parameters must be an object schema")
    properties = header.parameters.get("properties")
    if isinstance(properties, dict) and "_assets" in properties:
        raise SkillToolFileError(
            filename, parameters_line, "parameter '_assets' is reserved for the listed assets"
        )
    _validate_schema(filename, parameters_line, "parameters", header.parameters)
    if header.output_schema is not None:
        _validate_schema(
            filename, _key_line(block, "output_schema"), "output_schema", header.output_schema
        )
    for entry in header.tools:
        if isinstance(entry, str) and (not entry.strip() or entry.startswith("skill:")):
            raise SkillToolFileError(
                filename,
                _key_line(block, "tools"),
                f"tools entry {entry!r} is not allowed; skill tools cannot be nested",
            )
    envs = [item.env for item in header.credentials]
    for env in envs:
        if env in _RESERVED_ENV or env.startswith("COGNIS_") or envs.count(env) > 1:
            raise SkillToolFileError(
                filename,
                _key_line(block, "credentials"),
                f"credential env {env!r} is reserved or repeated",
            )
    for host in header.network:
        if len(host) > 253 or not _HOST.fullmatch(host):
            raise SkillToolFileError(
                filename, _key_line(block, "network"), f"network entry {host!r} is not a host"
            )
    return header


def _module_candidates(name: str, roots: list[str]) -> list[str]:
    path = name.replace(".", "/")
    candidates: list[str] = []
    for root in roots:
        base = posixpath.join(root, path) if root else path
        candidates.extend((f"{base}.py", f"{base}/__init__.py"))
    return candidates


def _local_module(name: str, files: Mapping[str, bytes | None], roots: list[str]) -> str | None:
    return next((item for item in _module_candidates(name, roots) if item in files), None)


def _is_package_prefix(name: str, files: Mapping[str, bytes | None], roots: list[str]) -> bool:
    """Whether ``name`` is a directory of local modules (an implicit namespace package)."""
    path = name.replace(".", "/")
    prefixes = [f"{posixpath.join(root, path) if root else path}/" for root in roots]
    return any(
        candidate.endswith(".py") and candidate.startswith(prefix)
        for candidate in files
        for prefix in prefixes
    )


def _imported_names(
    filename: str, tree: ast.AST, *, module: str | None, is_package: bool
) -> list[tuple[str, int, list[str]]]:
    """Return (absolute module name, line, imported names) for every import."""
    found: list[tuple[str, int, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, node.lineno, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
            if not node.level:
                found.append((node.module or "", node.lineno, names))
                continue
            if module is None:
                raise SkillToolFileError(
                    filename, node.lineno, "relative imports are not supported in tool files"
                )
            package = module.split(".") if is_package else module.split(".")[:-1]
            if node.level - 1 > len(package) or (node.level - 1 == len(package) and not package):
                raise SkillToolFileError(
                    filename, node.lineno, "relative import goes beyond the skill"
                )
            base = package[: len(package) - (node.level - 1)]
            target = ".".join([*base, *([node.module] if node.module else [])])
            if not target:
                raise SkillToolFileError(
                    filename, node.lineno, "relative import goes beyond the skill"
                )
            found.append((target, node.lineno, names))
    return found


def _resolve_imports(
    filename: str,
    tree: ast.AST,
    files: Mapping[str, bytes | None],
    roots: list[str],
    resolution: _Resolution,
    *,
    module: str | None = None,
    is_package: bool = False,
) -> None:
    for target, line, names in _imported_names(
        filename, tree, module=module, is_package=is_package
    ):
        parts = target.split(".")
        top = parts[0]
        if _local_module(top, files, roots) is None and not _is_package_prefix(top, files, roots):
            continue
        if top in sys.stdlib_module_names:
            raise SkillToolFileError(
                filename, line, f"local module '{top}' shadows the standard library"
            )
        for index in range(1, len(parts) + 1):
            name = ".".join(parts[:index])
            source = _local_module(name, files, roots)
            if source is None:
                if _is_package_prefix(name, files, roots):
                    continue
                raise SkillToolFileError(
                    filename, line, f"module '{name}' is not a .py asset of this skill"
                )
            _add_module(name, source, files, roots, resolution)
        for imported in names:
            submodule = f"{target}.{imported}"
            source = _local_module(submodule, files, roots)
            if imported != "*" and source is not None:
                _add_module(submodule, source, files, roots, resolution)


def _add_module(
    name: str,
    filename: str,
    files: Mapping[str, bytes | None],
    roots: list[str],
    resolution: _Resolution,
) -> None:
    if name in resolution.modules:
        return
    if is_tool_file(filename):
        raise SkillToolFileError(filename, 1, "tool files cannot be imported")
    content = files[filename]
    source = _decode(filename, content, limit=MAX_MODULE_BYTES, what="helper module")
    assert content is not None
    resolution.module_bytes += len(content)
    if resolution.module_bytes > MAX_MODULE_BYTES:
        raise SkillToolFileError(
            filename, 1, f"helper modules together exceed {MAX_MODULE_BYTES} bytes"
        )
    resolution.modules[name] = SkillProgramModule(
        name=name, filename=filename, content_hash=hashlib.sha256(content).hexdigest()
    )
    blocks = _blocks(filename, source)
    if any(block.kind != "script" for block in blocks) or len(blocks) > 1:
        raise SkillToolFileError(
            filename, 1, "helper modules may carry only one PEP 723 script block"
        )
    dependencies, python = _script_metadata(filename, blocks[0] if blocks else None)
    resolution.dependencies |= dependencies
    resolution.python &= python
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        raise SkillToolFileError(filename, exc.lineno or 1, f"syntax error: {exc.msg}") from exc
    _resolve_imports(
        filename,
        tree,
        files,
        roots,
        resolution,
        module=name,
        is_package=filename.endswith("/__init__.py") or filename == "__init__.py",
    )


def _parse_tool_file(filename: str, files: Mapping[str, bytes | None]) -> SkillToolSpec:
    content = files[filename]
    source = _decode(filename, content, limit=MAX_TOOL_FILE_BYTES, what="tool file")
    assert content is not None
    blocks = _blocks(filename, source)
    tool_blocks = [block for block in blocks if block.kind == "cognis-tool"]
    script_blocks = [block for block in blocks if block.kind == "script"]
    other = [block for block in blocks if block.kind not in {"cognis-tool", "script"}]
    if other:
        raise SkillToolFileError(
            filename, other[0].line, f"unknown comment block type '{other[0].kind}'"
        )
    if len(tool_blocks) != 1:
        line = tool_blocks[1].line if len(tool_blocks) > 1 else 1
        raise SkillToolFileError(filename, line, "exactly one cognis-tool block is required")
    if len(script_blocks) > 1:
        raise SkillToolFileError(
            filename, script_blocks[1].line, "at most one script block is allowed"
        )
    header = _header(filename, tool_blocks[0])
    dependencies, python = _script_metadata(filename, script_blocks[0] if script_blocks else None)
    try:
        tree = compile(
            source,
            filename,
            "exec",
            flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
            dont_inherit=True,
        )
    except SyntaxError as exc:
        raise SkillToolFileError(filename, exc.lineno or 1, f"syntax error: {exc.msg}") from exc
    directory = posixpath.dirname(filename)
    roots = [directory, ""] if directory else [""]
    resolution = _Resolution(dependencies=set(dependencies), python=python)
    _resolve_imports(filename, tree, files, roots, resolution)
    asset_bytes = 0
    for asset in header.assets:
        if asset not in files:
            raise SkillToolFileError(
                filename,
                _key_line(tool_blocks[0], "assets"),
                f"asset '{asset}' is not part of this skill",
            )
        asset_content = files[asset]
        if asset_content is None:
            raise SkillToolFileError(
                filename,
                _key_line(tool_blocks[0], "assets"),
                f"asset '{asset}' is not a loadable text file",
            )
        _decode(asset, asset_content, limit=MAX_ASSET_BYTES, what=f"asset '{asset}'")
        assert asset_content is not None
        asset_bytes += len(asset_content)
        if asset_bytes > MAX_ASSET_BYTES:
            raise SkillToolFileError(
                filename,
                _key_line(tool_blocks[0], "assets"),
                f"listed assets together exceed {MAX_ASSET_BYTES} bytes",
            )
    requirements = sorted(resolution.dependencies)
    requires_python = str(resolution.python) or None
    environment_key = (
        hashlib.sha256(
            json.dumps(
                {"dependencies": requirements, "requires_python": requires_python},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if requirements
        else None
    )
    wall_seconds = header.limits.wall_seconds or DEFAULT_WALL_SECONDS
    program = SkillProgramSpec(
        file_hash=hashlib.sha256(content).hexdigest(),
        side_effects=header.side_effects,
        tools=header.tools,
        assets=header.assets,
        output_schema=header.output_schema,
        limits=header.limits.model_dump(exclude_none=True),
        modules=[resolution.modules[name] for name in sorted(resolution.modules)],
        dependencies=requirements,
        requires_python=requires_python,
        environment_key=environment_key,
        credentials=header.credentials,
        network=header.network,
    )
    return SkillToolSpec(
        name=tool_name_for(filename),
        description=header.description,
        parameters=header.parameters,
        read_only=not header.side_effects,
        timeout_seconds=wall_seconds,
        recipe=SkillToolRecipe(
            mode=PROGRAM_RECIPE_MODE,
            entry=filename,
            timeout_seconds=wall_seconds,
            program=program,
        ),
    )


__all__ = [
    "SkillToolFileError",
    "derive_program_tool_specs",
    "is_tool_file",
    "tool_name_for",
]
