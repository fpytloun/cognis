"""Cognis-native tool files: what a ``<name>.cognis.py`` header publishes or rejects."""

from __future__ import annotations

import pytest

from cognis.tools.skill_tool_file import SkillToolFileError, derive_program_tool_specs

_HEADER = """\
# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx>=0.27"]
# ///

# /// cognis-tool
# description = "Count the open items of a journal."
# side_effects = false
# tools = ["builtin:data_sql", { mcp_tool = "get_events", server = "work-*" }]
# assets = ["schema/v2.sql"]
# limits = { wall_seconds = 30, max_calls = 10 }
# network = ["api.example.org"]
# credentials = [{ env = "EXAMPLE_TOKEN", id = "example", field = "token" }]
#
# [parameters]
# type = "object"
# required = ["journal"]
# properties.journal = { type = ["string", "null"] }
#
# [output_schema]
# type = "object"
# ///
"""

_BODY = """\
from journal_lib import count
rows = await cognis.tools.data_sql(sql=inputs["_assets"]["schema/v2.sql"])
await cognis.emit({"open": count(rows)})
"""


def _files(tool: str = _HEADER + _BODY, **extra: bytes | None) -> dict[str, bytes | None]:
    files: dict[str, bytes | None] = {
        "tools/count_items.cognis.py": tool.encode(),
        "tools/journal_lib.py": (
            b"# /// script\n# dependencies = ['PyYAML>=6']\n# ///\n"
            b"from shared.render import text\n\ndef count(rows):\n    return len(rows.data)\n"
        ),
        "shared/render.py": b"def text(value):\n    return str(value)\n",
        "schema/v2.sql": b"SELECT 1;\n",
        "images/logo.png": None,
    }
    files.update(extra)
    return files


def test_header_publishes_the_tool_contract_and_resolves_helpers() -> None:
    (spec,) = derive_program_tool_specs(_files())

    assert spec.name == "count_items"
    assert spec.description == "Count the open items of a journal."
    assert spec.read_only is True
    assert spec.timeout_seconds == 30
    assert spec.parameters["properties"]["journal"] == {"type": ["string", "null"]}
    assert spec.recipe is not None and spec.recipe.mode == "program"
    assert spec.recipe.entry == "tools/count_items.cognis.py"
    program = spec.recipe.program
    assert program is not None
    assert program.tools[0] == "builtin:data_sql"
    assert program.tools[1].model_dump() == {"mcp_tool": "get_events", "server": "work-*"}
    assert program.assets == ["schema/v2.sql"]
    assert program.output_schema == {"type": "object"}
    assert program.limits.max_calls == 10
    # Helper modules are resolved transitively, searched next to the tool file first.
    assert [(item.name, item.filename) for item in program.modules] == [
        ("journal_lib", "tools/journal_lib.py"),
        ("shared.render", "shared/render.py"),
    ]
    # A helper's own PEP 723 block joins the tool's dependency set.
    assert program.dependencies == ["PyYAML>=6", "httpx>=0.27"]
    assert program.requires_python == ">=3.12"
    assert program.environment_key is not None
    assert [item.id for item in program.credentials] == ["example"]
    assert program.network == ["api.example.org"]


def test_a_tool_without_dependencies_has_no_environment() -> None:
    source = (
        '# /// cognis-tool\n# description = "Say hello."\n# ///\nawait cognis.emit({"hi": 1})\n'
    )
    (spec,) = derive_program_tool_specs({"hello.cognis.py": source.encode()})

    assert spec.recipe is not None and spec.recipe.program is not None
    assert spec.recipe.program.dependencies == []
    assert spec.recipe.program.environment_key is None
    assert spec.recipe.program.needs_program_environments is False
    assert spec.parameters == {"type": "object", "properties": {}}

    # Older executors ignore requires-python, so a constraint alone needs the capability.
    constrained = '# /// script\n# requires-python = ">=3.12"\n# ///\n\n' + source
    (spec,) = derive_program_tool_specs({"hello.cognis.py": constrained.encode()})
    assert spec.recipe is not None and spec.recipe.program is not None
    assert spec.recipe.program.needs_program_environments is True


@pytest.mark.parametrize(
    ("tool", "extra", "line", "reason"),
    [
        (
            _HEADER.replace('description = "Count the open items of a journal."', "description ="),
            {},
            7,
            "invalid TOML in the cognis-tool block",
        ),
        (_HEADER.replace("side_effects = false", "secret = 1") + _BODY, {}, 8, "secret"),
        (
            _HEADER.replace("# ///\n\n# /// cognis-tool", "# ///\n# /// cognis-tool"),
            {},
            5,
            "empty line",
        ),
        ("await cognis.emit({})\n", {}, 1, "exactly one cognis-tool block"),
        (
            '# /// cognis-tool\n# description = "X."\n# ///\n\n'
            '# /// script\n# dependencies = ["httpx"]\nimport httpx\n',
            {},
            5,
            "no closing",
        ),
        (_HEADER.replace("httpx>=0.27", "httpx>>0.27") + _BODY, {}, 1, "invalid requirement"),
        (
            _HEADER.replace('# type = "object"\n# ///', '# type = "nonsense"\n# ///') + _BODY,
            {},
            20,
            "output_schema is not a valid JSON Schema",
        ),
        (_HEADER + _BODY + "if broken\n", {}, 26, "syntax error"),
        (_HEADER + "import journal_lib.missing\n", {}, 23, "journal_lib.missing"),
        (_HEADER.replace("schema/v2.sql", "schema/v3.sql") + _BODY, {}, 10, "schema/v3.sql"),
        (
            _HEADER.replace('assets = ["schema/v2.sql"]', 'assets = ["images/logo.png"]') + _BODY,
            {},
            10,
            "not a loadable text file",
        ),
        (_HEADER + "import json\n", {"tools/json.py": b"x = 1\n"}, 23, "standard library"),
        (_HEADER + _BODY, {"tools/journal_lib.py": b"from . import x\n"}, 1, "beyond the skill"),
        (
            _HEADER.replace('"builtin:data_sql", ', '"skill:other:tool", ') + _BODY,
            {},
            9,
            "cannot be nested",
        ),
        (_HEADER.replace("EXAMPLE_TOKEN", "COGNIS_PTC_TOKEN") + _BODY, {}, 13, "reserved"),
        (
            _HEADER.replace("properties.journal", "properties._assets") + _BODY,
            {},
            15,
            "'_assets' is reserved",
        ),
    ],
    ids=[
        "toml",
        "unknown-key",
        "adjacent-blocks",
        "no-header",
        "unterminated-block",
        "requirement",
        "json-schema",
        "syntax",
        "missing-module",
        "missing-asset",
        "binary-asset",
        "stdlib-shadow",
        "relative-import",
        "nested-skill-tool",
        "reserved-env",
        "reserved-parameter",
    ],
)
def test_invalid_tool_files_are_rejected_with_file_and_line(
    tool: str, extra: dict[str, bytes | None], line: int, reason: str
) -> None:
    with pytest.raises(SkillToolFileError) as error:
        derive_program_tool_specs(_files(tool, **extra))

    message = str(error.value)
    assert message.startswith(f"{error.value.filename}:{line}: "), message
    assert reason in message


def test_tool_names_are_unique_valid_stems_that_do_not_shadow_authored_tools() -> None:
    hello = b'# /// cognis-tool\n# description = "Hi."\n# ///\nawait cognis.emit(1)\n'

    with pytest.raises(SkillToolFileError, match="also declared"):
        derive_program_tool_specs({"a/hello.cognis.py": hello, "b/hello.cognis.py": hello})
    with pytest.raises(SkillToolFileError, match="must match"):
        derive_program_tool_specs({"Hello-World.cognis.py": hello})
    with pytest.raises(SkillToolFileError, match="clashes with a tool declared"):
        derive_program_tool_specs({"hello.cognis.py": hello}, reserved_names={"hello"})
