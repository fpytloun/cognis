"""Contract for interactive, data-backed calendars and anniversaries."""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from cognis.models.rich_actions import RowActionIcon, TableRowAction
from cognis.models.rich_data import NAME_PATTERN, Definition
from cognis.models.rich_genealogy import DataField
from cognis.models.rich_map import MapLink
from cognis.rendering.chart_colors import CHART_HUE_TOKENS

MAX_EVENT_SPAN_DAYS = 366


class CalendarCategory(Definition):
    """Presentation for one event category."""

    label: str = Field(min_length=1, max_length=60)
    color: str | None = Field(default=None, json_schema_extra={"enum": [*CHART_HUE_TOKENS, None]})
    anniversary: str | None = Field(
        default=None,
        min_length=4,
        max_length=60,
        description=(
            "Label of a yearly occurrence; {n} is replaced by its number, "
            "e.g. '{n}. narozeniny' or '{n}th wedding anniversary'."
        ),
    )

    @field_validator("color")
    @classmethod
    def check_color(cls, value: str | None) -> str | None:
        if value is not None and value not in CHART_HUE_TOKENS:
            raise ValueError("color must be a chart hue token")
        return value

    @field_validator("anniversary")
    @classmethod
    def check_anniversary(cls, value: str | None) -> str | None:
        if value is not None and "{n}" not in value:
            raise ValueError("anniversary must contain {n}")
        return value


class CalendarAddAction(Definition):
    """Action prefilled with the clicked day as YYYY-MM-DD."""

    run: str = Field(pattern=NAME_PATTERN)
    label: str | None = Field(default=None, min_length=1, max_length=60)
    icon: RowActionIcon | None = None
    inputs: dict[str, Literal["date"]] = Field(min_length=1, max_length=24)


class CalendarBlock(Definition):
    """Month view and agenda of document events, optionally repeating every year."""

    type: Literal["calendar"]
    title: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"\S")
    events: DataField = Field(
        description=(
            "Rows id, date (YYYY-MM-DD), title and optional end, category, detail, "
            "repeat ('yearly' or null)."
        )
    )
    view: Literal["month", "agenda"] = Field(
        default="month", exclude_if=lambda value: value == "month"
    )
    repeat: Literal["yearly"] | None = Field(
        default=None, description="Default for rows without a repeat value."
    )
    categories: (
        dict[Annotated[str, Field(min_length=1, max_length=64)], CalendarCategory] | None
    ) = Field(default=None, max_length=24)
    link: MapLink | None = None
    add_action: CalendarAddAction | None = None
    event_actions: Annotated[list[TableRowAction], Field(min_length=1, max_length=8)] | None = None
    agenda_days: int = Field(default=365, ge=1, le=1830, exclude_if=lambda value: value == 365)
    week_start: Literal["monday", "sunday"] = Field(
        default="monday", exclude_if=lambda value: value == "monday"
    )
    fallback: str | None = Field(
        default=None,
        min_length=1,
        max_length=4096,
        pattern=r"\S",
        description="Markdown shown in PDF, HTML and Markdown exports.",
    )
    span: int | None = None
    surface: str | None = None

    @model_validator(mode="after")
    def check_calendar(self) -> CalendarBlock:
        if self.add_action and set(self.add_action.inputs.values()) != {"date"}:
            raise ValueError("add_action must map date")
        return self


def _iso_date(value: Any, column: str) -> date:
    # fromisoformat alone also accepts ten-character week dates such as 2026-W11-6.
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        raise ValueError(f"events.{column} must be a YYYY-MM-DD date; CAST({column} AS DATE)")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"events.{column} must be a valid YYYY-MM-DD date") from exc


def validate_rows(block_type: str, fields: dict[str, Any]) -> None:
    """Validate evaluated event rows."""
    rows = fields.get("events")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("events must evaluate to rows")
    if len(rows) > 10_000:
        raise ValueError("events must not exceed 10000 rows")
    # Ids are unique as text: actions and params carry them as text.
    ids: set[str] = set()
    for row in rows:
        key = row.get("id")
        if not ((isinstance(key, str) and 1 <= len(key) <= 256) or type(key) is int):
            raise ValueError("events.id must be a string or integer")
        if type(key) is int and abs(key) > 2**53 - 1:
            raise ValueError(
                "events.id exceeds the JavaScript safe integer range; CAST(id AS VARCHAR)"
            )
        if str(key) in ids:
            raise ValueError("events ids must be unique, also as text")
        ids.add(str(key))
        start = _iso_date(row.get("date"), "date")
        if row.get("end") is not None:
            end = _iso_date(row["end"], "end")
            if end < start:
                raise ValueError("events.end must not be before date")
            if (end - start).days >= MAX_EVENT_SPAN_DAYS:
                raise ValueError(f"events must not span more than {MAX_EVENT_SPAN_DAYS} days")
        title = row.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("events.title must be a non-empty string")
        for column in ("category", "detail"):
            if row.get(column) is not None and not isinstance(row[column], str):
                raise ValueError(f"events.{column} must be a string or null")
        if row.get("repeat") not in (None, "yearly", "none"):
            raise ValueError("events.repeat must be 'yearly', 'none' or null")
