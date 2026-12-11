"""Definition-only contracts for published Rich analytics."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Annotated, Any, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from cognis.models.artifact import ARTIFACT_PURPOSE_PATTERN
from cognis.models.rich_live import LIVE_BLOCKS
from cognis.rendering.rich_pages import rich_block_roots

NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_]{0,47}$"
ARTIFACT_PATTERN = r"^art_[0-9a-f]{32}$"
BINDABLE_FIELDS: dict[str, dict[str, bool]] = {
    "metric": {"value": True, "delta": True, "tone": True, "delta_detail": True, "sparkline": True},
    "chart": {"series": True},
    "table": {"rows": True},
    "data_table": {"rows": True},
    "key_value": {"items": True},
    "status_grid": {"items": False},
    "markdown": {"content": False},
    "video": {"video": False, "caption": False},
    **{kind: dict.fromkeys(spec.data_fields, True) for kind, spec in LIVE_BLOCKS.items()},
}
# The signed-in reader's email, bound only in a family tree's `home` query; empty for
# link readers. It reaches the query and nothing else in the document or its results.
VIEWER_EMAIL_PARAM = "viewer_email"
# Live block param references must name a declared text param.
FILTER_TYPES = {
    "select": "enum",
    "segmented": "enum",
    "date_range": "date_range",
    "toggle": "boolean",
    "search": "text",
}


class Definition(BaseModel):
    """Strict definition, without controller or evaluated state."""

    model_config = ConfigDict(extra="forbid", strict=True)


class Binding(Definition):
    bind: str = Field(min_length=1, max_length=8192)


class Query(Definition):
    query: str = Field(min_length=1, max_length=16384)


class DataSource(Definition):
    artifact: str = Field(pattern=ARTIFACT_PATTERN)
    pinned: str | None = Field(default=None, pattern=ARTIFACT_PATTERN)


class EnumParameter(Definition):
    type: Literal["enum"]
    multiple: bool = False
    options: list[str | int | float] | Binding
    default: str | int | float | list[str | int | float] | None = None


# Calendar presets resolved in the document timezone, with the longest span each
# can cover. `this_*` periods end at the start of tomorrow, like `last_N_days`.
CALENDAR_DATE_PRESETS: dict[str, int] = {
    "today": 1,
    "this_week": 7,
    "last_week": 7,
    "this_month": 31,
    "last_month": 31,
    "this_year": 366,
    "last_year": 366,
}
LAST_DAYS_PRESET = re.compile(r"last_([1-9][0-9]{0,3})_days")


def date_preset_span(value: str) -> int | None:
    """Return the longest span of a date range preset, or None when unknown."""
    if value in CALENDAR_DATE_PRESETS:
        return CALENDAR_DATE_PRESETS[value]
    match = LAST_DAYS_PRESET.fullmatch(value)
    return int(match[1]) if match else None


class DateRangeParameter(Definition):
    type: Literal["date_range"]
    default: str | list[str]
    max_span_days: int = Field(ge=1, le=3660)
    presets: list[str] | None = Field(default=None, min_length=1, max_length=12)

    @model_validator(mode="after")
    def check_presets(self) -> DateRangeParameter:
        named = [self.default] if isinstance(self.default, str) else []
        for value in [*named, *(self.presets or [])]:
            span = date_preset_span(value)
            if span is None:
                raise ValueError(
                    f"unknown date range preset {value!r}; use last_N_days or one of "
                    + ", ".join(CALENDAR_DATE_PRESETS)
                )
            if span > self.max_span_days:
                raise ValueError(f"date range preset {value!r} exceeds max_span_days")
        if self.presets is not None and len(set(self.presets)) != len(self.presets):
            raise ValueError("date range presets must be distinct")
        return self


class NumberDefinition(Definition):
    """Bounds shared by number parameters and number action inputs."""

    type: Literal["number"]
    min: float = Field(allow_inf_nan=False)
    max: float = Field(allow_inf_nan=False)


class NumberParameter(NumberDefinition):
    default: float = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def check_bounds(self) -> NumberParameter:
        if not self.min <= self.default <= self.max:
            raise ValueError("default must be within min and max")
        return self


class BooleanParameter(Definition):
    type: Literal["boolean"]
    default: bool = False


class TextDefinition(Definition):
    """Length bound shared by text parameters and text action inputs."""

    type: Literal["text"]
    max_length: int = Field(ge=1, le=2048)


class TextParameter(TextDefinition):
    default: str = ""
    transient: bool = Field(
        default=False,
        exclude_if=lambda value: value is False,
        description=(
            "Navigation state such as the selected person: kept in the URL but not among the "
            "reader's remembered filters; a change keeps the current data shown while it loads."
        ),
    )

    @model_validator(mode="after")
    def check_length(self) -> TextParameter:
        if len(self.default) > self.max_length:
            raise ValueError("default exceeds max_length")
        return self


Parameter = Annotated[
    EnumParameter | DateRangeParameter | NumberParameter | BooleanParameter | TextParameter,
    Field(discriminator="type"),
]
PARAMETER_ADAPTER: TypeAdapter[Parameter] = TypeAdapter(Parameter)


def field_definition(value: Any, *, sql: bool = True) -> Binding | Query | None:
    """Validate a tagged field, or return None for an ordinary literal."""
    if not isinstance(value, dict) or not ({"bind", "query"} & value.keys()):
        return None
    if "bind" in value:
        return Binding.model_validate(value)
    if not sql:
        raise ValueError("this field supports bind, not query")
    return Query.model_validate(value)


def block_definitions(block: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield every stored bind/query definition of one block with its field path.

    Bindable fields are keyed by their name; custom block data by `data.<name>`.
    """
    for key in BINDABLE_FIELDS.get(block.get("type", ""), {}):
        definition = block.get(key)
        if isinstance(definition, dict) and {"bind", "query"} & definition.keys():
            yield key, definition
    data = block.get("data")
    if block.get("type") == "custom" and isinstance(data, dict):
        for name, definition in data.items():
            if isinstance(definition, dict):
                yield f"data.{name}", definition


def validate_data_contract(payload: dict[str, Any]) -> None:
    """Validate sources, parameters and control references without reading data."""
    from cognis.models.deliverable import RichPayloadValidationError

    def fail(path: str, expected: str) -> None:
        raise RichPayloadValidationError(
            reason="invalid_rich_data_definition", path=path, expected=expected
        )

    for key, cap, adapter in (
        ("data_sources", 16, DataSource.model_validate),
        ("params", 24, PARAMETER_ADAPTER.validate_python),
    ):
        values = payload.get(key, {})
        if not isinstance(values, dict) or len(values) > cap:
            fail(f"$.{key}", f"object with at most {cap} named definitions")
        for name, value in values.items():
            if not isinstance(name, str) or re.fullmatch(NAME_PATTERN, name) is None:
                fail(f"$.{key}", "bounded identifiers matching " + NAME_PATTERN)
            try:
                parsed = adapter(value)
                if (
                    isinstance(parsed, EnumParameter)
                    and isinstance(parsed.options, list)
                    and (
                        len(parsed.options) > 2000
                        or any(
                            isinstance(item, str) and len(item) > 2048 for item in parsed.options
                        )
                    )
                ):
                    raise ValueError("enum options exceed bounds")
            except ValueError as exc:
                fail(f"$.{key}.{name}", str(exc))
    timezone = payload.get("timezone", "UTC")
    try:
        if not isinstance(timezone, str) or len(timezone) > 64:
            raise ValueError
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        fail("$.timezone", "IANA timezone")

    def visit(blocks: list[dict[str, Any]], path: str) -> None:
        for index, block in enumerate(blocks):
            block_path = f"{path}[{index}]"
            kind = block.get("type", "")
            if kind == "data_table" and not (
                isinstance(block.get("row_key"), str) and 0 < len(block["row_key"]) <= 128
            ):
                fail(f"{block_path}.row_key", "declared row key column (1–128 characters)")
            if kind == "data_table" and isinstance(block.get("columns"), list):
                priorities = []
                for column_index, column in enumerate(block.get("columns", [])):
                    if isinstance(column, dict) and "image_purpose" in column:
                        purpose = column["image_purpose"]
                        if (
                            column.get("format") != "image"
                            or not isinstance(purpose, str)
                            or ARTIFACT_PURPOSE_PATTERN.fullmatch(purpose) is None
                            or purpose == "action_input"
                        ):
                            fail(
                                f"{block_path}.columns[{column_index}].image_purpose",
                                "artifact purpose (lowercase identifier) on a format image "
                                "column; action uploads need no purpose",
                            )
                    if isinstance(column, dict) and "priority" in column:
                        priority = column["priority"]
                        if type(priority) is not int or priority not in (1, 2, 3):
                            fail(
                                f"{block_path}.columns[{column_index}].priority",
                                "1 (phone and desktop), 2 (desktop), or 3 (detail only)",
                            )
                        priorities.append(priority)
                if priorities and 1 not in priorities:
                    fail(f"{block_path}.columns", "at least one priority 1 column")
            if kind == "data_table" and "detail_columns" in block:
                keys = block["detail_columns"]
                declared = {
                    column.get("key")
                    for column in block.get("columns") or []
                    if isinstance(column, dict)
                }
                if not (
                    isinstance(keys, list)
                    and 0 < len(keys) <= 64
                    and all(isinstance(key, str) and key in declared for key in keys)
                    and len(set(keys)) == len(keys)
                ):
                    fail(
                        f"{block_path}.detail_columns",
                        "1–64 unique keys of declared columns, in display order; to show a "
                        "field only in the expanded row, declare it as a column with "
                        "priority 3",
                    )
            if kind == "data_table" and isinstance(block.get("columns"), list):
                for column_index, column in enumerate(block["columns"]):
                    link = column.get("link") if isinstance(column, dict) else None
                    if link is None:
                        continue
                    parameter = (
                        payload.get("params", {}).get(link.get("param"))
                        if isinstance(link, dict) and isinstance(link.get("param"), str)
                        else None
                    )
                    if not (
                        isinstance(link, dict)
                        and set(link) == {"param", "value"}
                        and parameter is not None
                        and parameter.get("type") == "text"
                        and isinstance(link["value"], str)
                        and 0 < len(link["value"]) <= 128
                    ):
                        fail(
                            f"{block_path}.columns[{column_index}].link",
                            "{param, value}: a declared text param and the row column whose "
                            "value a click sets it to",
                        )
            if kind in LIVE_BLOCKS:
                if not payload.get("data_sources"):
                    fail(block_path, f"declared data_sources for {kind}")
                for field in LIVE_BLOCKS[kind].param_fields:
                    name = block.get(field)
                    if name is None:
                        continue
                    parameter = payload.get("params", {}).get(name)
                    if not parameter or parameter["type"] != "text":
                        fail(f"{block_path}.{field}", "declared text parameter")
                if kind in {"map", "calendar"} and block.get("link"):
                    parameter = payload.get("params", {}).get(block["link"]["param"])
                    if not parameter or parameter["type"] != "text":
                        fail(f"{block_path}.link.param", "declared text parameter")
                page = block.get("tree_page")
                if page is not None and page not in {
                    item.get("id") for item in payload.get("pages", [])
                }:
                    fail(f"{block_path}.tree_page", "id of a page of this document")
            if kind == "custom":
                # The live data controller owns data and params; it runs only with sources.
                for field in ("data", "params"):
                    if block.get(field) and not payload.get("data_sources"):
                        fail(f"{block_path}.{field}", f"declared data_sources for custom {field}")
                for name in block.get("params", []):
                    if name not in payload.get("params", {}):
                        fail(f"{block_path}.params", f"declared parameter {name!r}")
            if kind in FILTER_TYPES:
                name = block.get("param")
                parameter = payload.get("params", {}).get(name) if isinstance(name, str) else None
                if not parameter or parameter["type"] != FILTER_TYPES[kind]:
                    fail(f"{block_path}.param", f"declared {FILTER_TYPES[kind]} parameter")
            for key, value in block.items():
                if (
                    isinstance(value, dict)
                    and {"bind", "query"} & value.keys()
                    and key not in BINDABLE_FIELDS.get(kind, {})
                    # Keys of a colour map are series names, which may be "bind" or "query".
                    and key != "series_colors"
                ):
                    fail(f"{block_path}.{key}", "literal field; binding is not supported here")
            for key in ("blocks", "children", "items"):
                children = block.get(key)
                if isinstance(children, list):
                    visit(
                        [c if isinstance(c, dict) else {} for c in children],
                        f"{block_path}.{key}",
                    )

    for blocks, path in rich_block_roots(payload):
        visit(blocks, path)


def inline_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline the finite analytics contracts for nesting in the tool schema."""
    definitions = schema.get("$defs", {})

    def inline(value: Any) -> Any:
        if isinstance(value, list):
            return [inline(item) for item in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            return inline(definitions[value["$ref"].removeprefix("#/$defs/")])
        return {key: inline(item) for key, item in value.items() if key != "$defs"}

    return cast(dict[str, Any], inline(schema))


class SourceRevision(Definition):
    lineage_id: str
    artifact_id: str
    revision: int
    source_time: str


class RichDefinitionResponse(Definition):
    """Public publication fields only; no private task or conversation metadata."""

    deliverable_id: str
    title: str
    rich_payload: dict[str, Any]


class BlockData(Definition):
    """Evaluated fields with explicit failure and freshness semantics."""

    status: Literal["fresh", "empty", "stale", "failed", "unavailable"]
    fields: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    diagnostic: str | None = Field(default=None, exclude=True)
    source_time: str | None = None


class DeliverableDataResponse(Definition):
    deliverable_id: str
    source_vector: dict[str, SourceRevision]
    params: dict[str, Any]
    default_params: dict[str, Any] = Field(default_factory=dict)
    options: dict[str, list[Any]] = Field(default_factory=dict)
    # Enum choices per action input, as an index into action_choice_sets.
    action_choices: dict[str, dict[str, int]] = Field(default_factory=dict)
    action_choice_sets: list[list[Any]] = Field(default_factory=list)
    # The same choices as one list per input, for viewers that do not ask for shared lists.
    action_options: dict[str, dict[str, list[Any]]] = Field(default_factory=dict)
    action_defaults: dict[str, dict[str, Any]] = Field(default_factory=dict)
    inputs: dict[str, Any] | None = None
    invalid_params: list[str] = Field(default_factory=list)
    blocks: dict[str, BlockData]
    media_manifest: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Document-wide chart colours by series key: a palette slot, or the author's
    # hue token or #rrggbb pin. The viewer resolves both against its theme.
    series_colors: dict[str, int | str] = Field(default_factory=dict)
    evaluated_at: str
    evaluator_version: str


class WatchDocument(Definition):
    view_id: str = Field(min_length=1, max_length=96)
    deliverable_id: str = Field(pattern=r"^dlv_[0-9a-f]{32}$")
    mode: Literal["follow", "pinned"]
    # The reader's conversation; a managed child's output is readable only there.
    accessor_conversation_id: str | None = Field(default=None, min_length=1, max_length=128)


class DocumentChanged(Definition):
    type: Literal["document_changed"] = "document_changed"
    action_runs_changed: bool = False
    view_id: str
    lineage_id: str
    head_id: str | None
    heads: dict[str, str | None] = Field(default_factory=dict)
    unavailable: bool = False
