"""Registry of interactive blocks whose evaluated data stays in the live viewer."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


def _validate_genealogy(block_type: str, fields: dict[str, Any]) -> None:
    from cognis.models.rich_genealogy import validate_rows

    validate_rows(block_type, fields)


def _validate_map(block_type: str, fields: dict[str, Any]) -> None:
    from cognis.models.rich_map import validate_rows

    validate_rows(block_type, fields)


def _validate_calendar(block_type: str, fields: dict[str, Any]) -> None:
    from cognis.models.rich_calendar import validate_rows

    validate_rows(block_type, fields)


@dataclass(frozen=True)
class LiveBlock:
    """Data and validation contract for a live-only block."""

    data_fields: tuple[str, ...]
    photo_columns: dict[str, str]
    param_fields: tuple[str, ...]
    validate_rows: Callable[[str, dict[str, Any]], None]


_GENEALOGY_PHOTOS = {"people": "photo", "person": "photo", "relatives": "photo", "photos": "photo"}
LIVE_BLOCKS = {
    "map": LiveBlock(("points",), {"points": "photo"}, (), _validate_map),
    "calendar": LiveBlock(("events",), {}, (), _validate_calendar),
    "family_tree": LiveBlock(
        ("people", "parents", "partners", "home"),
        _GENEALOGY_PHOTOS,
        ("focus_param", "open_param"),
        _validate_genealogy,
    ),
    "person_profile": LiveBlock(
        ("person", "facts", "events", "relatives", "photos", "documents", "notes", "sources"),
        _GENEALOGY_PHOTOS,
        ("param", "focus_param"),
        _validate_genealogy,
    ),
    "person_grid": LiveBlock(("people",), _GENEALOGY_PHOTOS, ("open_param",), _validate_genealogy),
    "photo_grid": LiveBlock(("photos",), _GENEALOGY_PHOTOS, ("open_param",), _validate_genealogy),
}


def crop_region(value: Any) -> list[float]:
    """A crop ``[x1, y1, x2, y2]`` in percent of the image (0-100, top left to bottom right)."""
    if (
        not isinstance(value, list)
        or len(value) != 4
        or any(type(item) not in (int, float) or not 0 <= item <= 100 for item in value)
        or not (value[0] < value[2] and value[1] < value[3])
    ):
        raise ValueError("crop must be [x1, y1, x2, y2] in percent with x1 < x2 and y1 < y2")
    return [float(item) for item in value]


def check_photo_crops(block_type: str, fields: dict[str, Any]) -> None:
    """Check each photo column's optional ``<column>_crop``; raise ValueError when invalid."""
    for name, column in LIVE_BLOCKS[block_type].photo_columns.items():
        rows = fields.get(name)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and row.get(f"{column}_crop") is not None:
                try:
                    crop_region(row[f"{column}_crop"])
                except ValueError as exc:
                    raise ValueError(f"{name}.{column}_crop: {exc}") from exc


def photo_refs(block_type: str, fields: dict[str, Any]) -> set[str]:
    """Return photo artifact references in evaluated live-only fields."""
    refs: set[str] = set()
    for name, column in LIVE_BLOCKS[block_type].photo_columns.items():
        rows = fields.get(name)
        if isinstance(rows, list):
            refs.update(
                row[column]
                for row in rows
                if isinstance(row, dict)
                and isinstance(row.get(column), str)
                and re.fullmatch(r"art_[0-9a-f]{32}", row[column])
            )
    return refs


def without_ungranted_photos(block_type: str, fields: dict[str, Any], granted: set[str]) -> None:
    """Clear photo references not covered by the document's purpose grant."""
    for name, column in LIVE_BLOCKS[block_type].photo_columns.items():
        rows = fields.get(name)
        if isinstance(rows, list):
            for row in rows:
                if (
                    isinstance(row, dict)
                    and row.get(column) is not None
                    and row[column] not in granted
                ):
                    row[column] = None
