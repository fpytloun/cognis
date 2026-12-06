"""Contract for interactive, data-backed maps."""

from __future__ import annotations

import math
import re
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from cognis.models.rich_actions import RowActionIcon, TableRowAction
from cognis.models.rich_data import NAME_PATTERN, Definition
from cognis.models.rich_genealogy import DataField, _GenealogyBlock
from cognis.rendering.chart_colors import CHART_HUE_TOKENS

MapIcon = Literal[
    "map-pin",
    "house",
    "baby",
    "heart",
    "cross",
    "church",
    "star",
    "flag",
    "camera",
    "building",
    "tent",
    "plane",
    "car",
    "briefcase",
    "graduation-cap",
]


class MapKind(Definition):
    """Presentation for one point category."""

    label: str = Field(min_length=1, max_length=60)
    color: str | None = Field(default=None, json_schema_extra={"enum": [*CHART_HUE_TOKENS, None]})
    icon: MapIcon | None = None

    @field_validator("color")
    @classmethod
    def check_color(cls, value: str | None) -> str | None:
        if value is not None and value not in CHART_HUE_TOKENS:
            raise ValueError("color must be a chart hue token")
        return value


class MapLink(Definition):
    """A point link sets a declared text parameter from a row column."""

    param: str = Field(pattern=NAME_PATTERN)
    value: str = Field(min_length=1, max_length=128)
    label: str | None = Field(default=None, max_length=60)


class MapAddAction(Definition):
    """Action prefilled from a clicked coordinate."""

    run: str = Field(pattern=NAME_PATTERN)
    label: str | None = Field(default=None, min_length=1, max_length=60)
    icon: RowActionIcon | None = None
    inputs: dict[str, Literal["lat", "lon"]] = Field(min_length=1, max_length=24)


class MapBlock(_GenealogyBlock):
    """Interactive map of document data points."""

    type: Literal["map"]
    points: DataField
    kinds: dict[Annotated[str, Field(min_length=1, max_length=64)], MapKind] | None = Field(
        default=None, max_length=24
    )
    link: MapLink | None = None
    add_action: MapAddAction | None = None
    move_action: TableRowAction | None = None
    point_actions: Annotated[list[TableRowAction], Field(min_length=1, max_length=8)] | None = None
    cluster: bool = Field(default=True, exclude_if=lambda value: value is True)
    height: int | None = Field(default=None, ge=240, le=2000)
    fill: bool = Field(default=False, exclude_if=lambda value: value is False)

    @model_validator(mode="after")
    def check_map(self) -> MapBlock:
        if self.fill and self.height is not None:
            raise ValueError("use at most one of height and fill")
        if self.add_action and set(self.add_action.inputs.values()) != {"lat", "lon"}:
            raise ValueError("add_action must map lat and lon")
        if self.move_action and not {"id", "lat", "lon"} <= set(self.move_action.inputs.values()):
            raise ValueError("move_action must map id, lat and lon")
        return self


def validate_rows(block_type: str, fields: dict[str, Any]) -> None:
    """Validate evaluated point rows without removing unlocated points."""
    rows = fields.get("points")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("points must evaluate to rows")
    if len(rows) > 10_000:
        raise ValueError("points must not exceed 10000 rows")
    # Ids are unique as text: actions and params carry them as text, so integer 1 and
    # string "1" would name the same point to a workflow.
    ids: set[str] = set()
    for row in rows:
        key = row.get("id")
        if not ((isinstance(key, str) and 1 <= len(key) <= 256) or type(key) is int):
            raise ValueError("points.id must be a string or integer")
        if type(key) is int and abs(key) > 2**53 - 1:
            raise ValueError(
                "points.id exceeds the JavaScript safe integer range; CAST(id AS VARCHAR)"
            )
        if str(key) in ids:
            raise ValueError("points ids must be unique, also as text")
        ids.add(str(key))
        if "lat" not in row or "lon" not in row:
            raise ValueError("points rows need lat and lon")
        lat, lon = row["lat"], row["lon"]
        if (lat is not None or lon is not None) and not (
            type(lat) in (int, float)
            and type(lon) in (int, float)
            and -90 <= lat <= 90
            and -180 <= lon <= 180
            and math.isfinite(lat)
            and math.isfinite(lon)
        ):
            raise ValueError("points coordinates must both be null or finite lat/lon in range")
        for column in ("label", "kind", "detail"):
            if row.get(column) is not None and not isinstance(row[column], str):
                raise ValueError(f"points.{column} must be a string or null")
        photo = row.get("photo")
        if photo is not None and not (
            isinstance(photo, str) and re.fullmatch(r"art_[0-9a-f]{32}", photo)
        ):
            raise ValueError("points.photo must be an artifact id or null")
