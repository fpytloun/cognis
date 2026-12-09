"""Derive viewer-safe Rich dependencies without retaining another document copy."""

from __future__ import annotations

import re

from sqlalchemy.ext.asyncio import AsyncSession

from cognis import json_codec as json
from cognis.core.content_projects import human_may_access_project_content
from cognis.core.rich_sources import resolve_sources
from cognis.models.deliverable import RichPayloadValidationError
from cognis.models.rich_details import RichArtifactDetail, RichDetailsResponse
from cognis.store.content_liveness import artifact_row_is_live
from cognis.store.document_people import person_may_read_document
from cognis.store.models import DeliverableRow
from cognis.store.queries import get_artifact_record


async def person_may_edit(
    session: AsyncSession, row: DeliverableRow, email: str | None, *, allow_edit: bool = True
) -> bool:
    """Whether a reader may change the document: its owner or a writer of its project."""
    return (
        allow_edit
        and email is not None
        and (
            row.owner_email == email
            or await human_may_access_project_content(
                session, project_id=row.project_id, user_email=email, access="write"
            )
        )
    )


async def rich_details(
    session: AsyncSession,
    row: DeliverableRow,
    *,
    viewer_email: str | None,
    include_source: bool = False,
    allow_edit: bool = True,
) -> RichDetailsResponse:
    """Filter artifact metadata using human read authority, never author authority."""
    payload = row.rich_payload or {}
    readable: set[str] = set()

    async def artifact(name: str, ref: str, pinned: bool | None = None) -> RichArtifactDetail:
        record = await get_artifact_record(session, ref)
        detail = RichArtifactDetail(
            name=name, format=record.mime_type if record else "Unknown", pinned=pinned
        )
        if (
            record is not None
            and artifact_row_is_live(record)
            and viewer_email is not None
            and await person_may_read_document(session, record, viewer_email)
        ):
            readable.add(ref)
            detail.artifact_id = ref
            detail.filename = record.filename
            detail.revision = record.revision
            detail.changed_at = record.created_at.isoformat()
        return detail

    data = []
    for name, declaration in payload.get("data_sources", {}).items():
        if not row.owner_email:
            ref = declaration.get("pinned") or declaration["artifact"]
            data.append(await artifact(name, ref, bool(declaration.get("pinned"))))
            continue
        try:
            resolved = await resolve_sources(
                session,
                {name: declaration},
                owner_email=row.owner_email,
                agent_id=row.author_agent_id or row.owner_agent_id,
                conversation_id=row.conversation_id,
            )
            ref = resolved[name].artifact_id
        except RichPayloadValidationError:
            ref = declaration.get("pinned") or declaration["artifact"]
        data.append(await artifact(name, ref, bool(declaration.get("pinned"))))
    media = []
    for index, entry in enumerate(payload.get("media_manifest", {}).values()):
        if isinstance(entry, dict) and isinstance(entry.get("artifact_ref"), str):
            media.append(await artifact(f"Image {index + 1}", entry["artifact_ref"]))
    can_edit = await person_may_edit(session, row, viewer_email, allow_edit=allow_edit)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    source = None
    if include_source and can_edit:
        # A writable document does not grant access to its dependencies.
        refs = set(re.findall(r"art_[0-9a-f]{32}", encoded))
        for ref in refs - readable:
            await artifact("", ref)
        filtered = {
            **payload,
            "media_manifest": {
                key: entry if entry.get("artifact_ref") in readable else {"restricted": True}
                for key, entry in payload.get("media_manifest", {}).items()
            },
        }
        source = json.dumps(filtered, ensure_ascii=False, indent=2)
        source = re.sub(
            r"art_[0-9a-f]{32}",
            lambda match: match[0] if match[0] in readable else "[restricted artifact]",
            source,
        )
    return RichDetailsResponse(
        data=data,
        media=media,
        size_bytes=len(encoded.encode()),
        can_view_source=can_edit,
        source=source,
    )
