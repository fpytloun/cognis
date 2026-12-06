"""Contracts of the genealogy blocks: family tree, person profile, people and photo grids.

The blocks are data-model neutral: a document maps its own source (Gramps ledger,
spreadsheet, JSON) to a few documented row shapes with ordinary bind/query
definitions. Photos are artifact IDs; a block's ``image_purpose`` grants readers
of the document the owner's raster images of that purpose, exactly like an image
column of a ``data_table``. A profile's ``document_purpose`` grants the owner's
PDFs and raster images of that purpose the same way, for its documents section.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter, model_validator

from cognis.models.artifact import ARTIFACT_PURPOSE_PATTERN
from cognis.models.rich_actions import TableRowAction
from cognis.models.rich_data import NAME_PATTERN, Binding, Definition, Query
from cognis.models.rich_live import LIVE_BLOCKS

PROFILE_SECTIONS = ("facts", "events", "relatives", "photos", "documents", "notes", "sources")
RELATIONS = frozenset({"parent", "partner", "child", "sibling"})
# How a child belongs to a parent in family_tree.parents; a missing value is birth.
PARENT_RELATIONS = frozenset({"birth", "adopted", "step", "foster", "unknown"})
_ARTIFACT_ID = re.compile(r"art_[0-9a-f]{32}")

Name = Annotated[str, Field(pattern=NAME_PATTERN)]
DataField = Binding | Query
ProfileSection = Literal["facts", "events", "relatives", "photos", "documents", "notes", "sources"]
ProfileActions = Annotated[list[TableRowAction], Field(min_length=1, max_length=8)]


class _GenealogyBlock(Definition):
    title: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"\S")
    image_purpose: str | None = Field(
        default=None,
        description=(
            "Artifact purpose of the owner's photos; grants every reader of the document "
            "those images, as an image column does."
        ),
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
    def check_purpose(self) -> _GenealogyBlock:
        for name in ("image_purpose", "document_purpose"):
            purpose = getattr(self, name, None)
            if purpose is not None and (
                ARTIFACT_PURPOSE_PATTERN.fullmatch(purpose) is None or purpose == "action_input"
            ):
                raise ValueError(f"{name} must be an artifact purpose other than action_input")
        return self


class FamilyTreeBlock(_GenealogyBlock):
    """Pan-and-zoom pedigree around one focused person, with photo cards."""

    type: Literal["family_tree"]
    people: DataField = Field(
        description=(
            "Rows id, name and optional birth, death, gender (M/F), photo (art_ id), "
            "photo_crop ([x1, y1, x2, y2] percent), living."
        )
    )
    parents: DataField = Field(
        description=(
            "Rows child, parent (person ids) and optional relation: birth (default), adopted, "
            "step, foster or unknown."
        )
    )
    partners: DataField | None = Field(default=None, description="Rows a, b (person ids).")
    home: Query | None = Field(
        default=None,
        description=(
            "Query returning at most one row with the id the tree centres on while focus_param "
            "is empty; `$viewer_email` is the signed-in reader's lower-case email (empty for "
            "link readers), e.g. the reader's own person, else a fallback."
        ),
    )
    focus_param: Name = Field(description="Declared text param holding the focused person id.")
    open_param: Name | None = Field(
        default=None,
        description="Declared text param a click sets to open a person_profile; omitted, a click refocuses.",
    )
    ancestors: int = Field(default=3, ge=1, le=8, description="Generations shown above the focus.")
    descendants: int = Field(
        default=2, ge=0, le=6, description="Generations shown below the focus."
    )
    height: int | None = Field(default=None, ge=240, le=2000)
    fill: bool = Field(
        default=False,
        exclude_if=lambda value: value is False,
        description="Fill the viewport below the page bar (single block of a page).",
    )

    @model_validator(mode="after")
    def check_size(self) -> FamilyTreeBlock:
        if self.fill and self.height is not None:
            raise ValueError("use at most one of height and fill")
        return self


class PersonProfileBlock(_GenealogyBlock):
    """Person card shown as a side panel (sheet on phones) while its param is set."""

    type: Literal["person_profile"]
    param: Name = Field(
        description="Declared text param with the shown person id; empty closes it."
    )
    focus_param: Name | None = Field(
        default=None, description="Text param of a family_tree; adds 'Show in tree'."
    )
    tree_page: Name | None = Field(
        default=None, description="Page id that holds the family_tree, opened by 'Show in tree'."
    )
    person: DataField = Field(
        description=(
            "At most one row: id, name and optional birth, death, birth_place, death_place, "
            "gender, photo, photo_crop, subtitle."
        )
    )
    facts: DataField | None = Field(default=None, description="Rows label, value.")
    events: DataField | None = Field(
        default=None, description="Rows label and optional date, place, description, id."
    )
    relatives: DataField | None = Field(
        default=None,
        description=(
            "Rows relation (parent|partner|child|sibling), id, name, optional birth, death, "
            "gender, photo, photo_crop, note."
        ),
    )
    photos: DataField | None = Field(
        default=None, description="Rows photo (art_ id), optional caption, id, photo_crop."
    )
    documents: DataField | None = Field(
        default=None,
        description="Rows id, artifact (art_ id), title and optional date, kind, mime_type.",
    )
    document_purpose: str | None = Field(
        default=None,
        description=(
            "Artifact purpose of the owner's documents (PDF or raster image scans); grants "
            "every reader of the document those files."
        ),
    )
    notes: DataField | None = Field(default=None, description="Rows text and optional title, id.")
    sources: DataField | None = Field(
        default=None, description="Rows title and optional detail, date, confidence, id."
    )
    actions: ProfileActions | None = Field(
        default=None, description="Header actions; inputs map action inputs to person columns."
    )
    section_actions: dict[ProfileSection, ProfileActions] | None = Field(
        default=None,
        description="Add actions shown in a section header; inputs map to person columns.",
    )
    row_actions: dict[ProfileSection, ProfileActions] | None = Field(
        default=None,
        description="Per-row actions of a section; inputs map to that section's columns.",
    )

    @model_validator(mode="after")
    def check_documents_grant(self) -> PersonProfileBlock:
        if self.documents is not None and self.document_purpose is None:
            raise ValueError("documents need a document_purpose that grants readers the files")
        return self


class PersonGridBlock(_GenealogyBlock):
    """Searchable cards of people with photos."""

    type: Literal["person_grid"]
    people: DataField = Field(
        description=(
            "Rows id, name and optional birth, death, gender, photo, photo_crop, place, surname."
        )
    )
    open_param: Name | None = Field(default=None, description="Text param a click sets.")


class PhotoGridBlock(_GenealogyBlock):
    """Photo wall with a lightbox; rows repeat a photo once per pictured person."""

    type: Literal["photo_grid"]
    photos: DataField = Field(
        description="Rows photo (art_ id) and optional caption, date, person, person_name."
    )
    open_param: Name | None = Field(default=None, description="Text param a person link sets.")


GENEALOGY_BLOCK_ADAPTER: TypeAdapter[
    FamilyTreeBlock | PersonProfileBlock | PersonGridBlock | PhotoGridBlock
] = TypeAdapter(
    Annotated[
        FamilyTreeBlock | PersonProfileBlock | PersonGridBlock | PhotoGridBlock,
        Field(discriminator="type"),
    ]
)


def genealogy_params(block: dict[str, Any]) -> list[tuple[str, str]]:
    """(field, param name) pairs a genealogy block reads or sets."""
    return [
        (key, block[key])
        for key in ("focus_param", "open_param", "param")
        if isinstance(block.get(key), str)
    ]


def _key(value: Any) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 256) or (
        isinstance(value, int) and not isinstance(value, bool)
    )


def validate_rows(block_type: str, fields: dict[str, Any]) -> None:
    """Check evaluated rows against the documented shapes; raise ValueError when not."""
    for name, rows in fields.items():
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"{name} must evaluate to rows")
        required = {
            "people": ("id",),
            "parents": ("child", "parent"),
            "partners": ("a", "b"),
            "person": ("id",),
            "home": ("id",),
            "relatives": ("relation", "id"),
        }.get(name, ())
        for row in rows:
            for column in required:
                if not _key(row.get(column)):
                    raise ValueError(f"{name} rows need a string or integer {column}")
            photo = row.get("photo") if name in LIVE_BLOCKS[block_type].photo_columns else None
            if photo is not None and not (isinstance(photo, str) and _ARTIFACT_ID.fullmatch(photo)):
                raise ValueError(f"{name}.photo must be an artifact id or null")
        if name == "relatives" and any(
            not isinstance(row["relation"], str) or row["relation"] not in RELATIONS for row in rows
        ):
            raise ValueError("relatives.relation must be parent, partner, child or sibling")
        if name == "parents" and any(
            row.get("relation") is not None
            and (not isinstance(row["relation"], str) or row["relation"] not in PARENT_RELATIONS)
            for row in rows
        ):
            raise ValueError(
                "parents.relation must be birth, adopted, step, foster, unknown or null"
            )
        if name in {"person", "home"} and len(rows) > 1:
            raise ValueError(f"{name} must evaluate to at most one row")
        if name == "people":
            ids = [row["id"] for row in rows]
            if len(set(ids)) != len(ids):
                raise ValueError("people ids must be unique")
        if (
            block_type == "photo_grid"
            and name == "photos"
            and any(row.get("photo") is None for row in rows)
        ):
            raise ValueError("photo_grid photos need a photo in every row")
        if name == "documents":
            for row in rows:
                if not _key(row.get("id")):
                    raise ValueError("documents rows need a string or integer id")
                artifact = row.get("artifact")
                if not (isinstance(artifact, str) and _ARTIFACT_ID.fullmatch(artifact)):
                    raise ValueError("documents.artifact must be an artifact id")
                if not (isinstance(row.get("title"), str) and row["title"].strip()):
                    raise ValueError("documents rows need a title")


def document_refs(fields: dict[str, Any]) -> set[str]:
    """Artifact IDs of a person_profile's evaluated documents."""
    rows = fields.get("documents")
    if not isinstance(rows, list):
        return set()
    return {
        row["artifact"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("artifact"), str)
        and _ARTIFACT_ID.fullmatch(row["artifact"])
    }


def with_granted_documents(fields: dict[str, Any], granted: dict[str, str]) -> None:
    """Give each document row the stored MIME type of its granted file, in place.

    ``granted`` maps artifact IDs to MIME types. A file the purpose grant does not
    cover reaches the reader as a row without ``artifact``; a row's own
    ``mime_type`` is replaced, because the viewer decides how to show the file by it.
    """
    rows = fields.get("documents")
    if not isinstance(rows, list):
        return
    for row in rows:
        if isinstance(row, dict):
            artifact = row.get("artifact")
            mime = granted.get(artifact) if isinstance(artifact, str) else None
            row["mime_type"] = mime
            if mime is None:
                row["artifact"] = None
