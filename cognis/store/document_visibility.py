"""Managed outputs require their explicit context, not global human grants."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from cognis.store.models import DeliverableRow, ManagedChannelBinding, ManagedConversationLink


def _managed_target(conversation_id: Any) -> ColumnElement[bool]:
    return sa.exists().where(ManagedConversationLink.target_conversation_id == conversation_id)


def channel_output_clause(model: Any, participant_email: str | None) -> ColumnElement[bool]:
    """The revision was written in a Cognis app channel whose participant is this person.

    Such a managed output stays fenced everywhere except toward that participant:
    its own channel may send it to them (``_sendable_deliverable``), and their
    resulting person grant opens it. Project readers, the owner's later lineage
    grants to anyone else, and other channels never do. ``None`` matches any
    participant, for the owner's own view of who holds a grant.
    """
    if model.conversation_id is None:
        return sa.false()
    return sa.exists().where(
        ManagedConversationLink.target_conversation_id == model.conversation_id,
        ManagedChannelBinding.link_id == ManagedConversationLink.link_id,
        ManagedChannelBinding.channel_type == "web",
        sa.true()
        if participant_email is None
        else ManagedChannelBinding.chat_id == participant_email,
    )


def person_grant_deliverable_clause(model: Any, person_email: str | None) -> ColumnElement[bool]:
    """Deliverables a person's live grant may open: unmanaged ones and their channel's outputs.

    ``None`` admits any channel participant, for the owner's own grant listing.
    """
    return sa.or_(unmanaged_deliverable_clause(model), channel_output_clause(model, person_email))


def unmanaged_deliverable_clause(model: Any) -> ColumnElement[bool]:
    """Apply the same managed-target fence to an ORM class or persisted row.

    A revision written in a managed conversation is a managed output only while
    its document has no earlier revision published outside managed conversations.
    Once it has one, managed children revise a regular document, so the fence is
    monotone along a lineage: following a readable revision to its head never
    lands on a fenced output.
    """
    if model.conversation_id is None:
        return sa.true()
    earlier = aliased(DeliverableRow)
    lineage = sa.func.coalesce(model.lineage_id, model.deliverable_id)
    return sa.or_(
        ~_managed_target(model.conversation_id),
        sa.exists().where(
            sa.or_(earlier.lineage_id == lineage, earlier.deliverable_id == lineage),
            earlier.revision <= model.revision,
            ~_managed_target(earlier.conversation_id),
        ),
    )


def published_lineage_clause(model: Any) -> ColumnElement[bool]:
    """The document has at least one revision published outside managed conversations.

    ``unmanaged_deliverable_clause`` fences a managed-origin revision for as long as
    nothing earlier was published, so grantees and project readers never see a managed
    child's revisions that came before the document was published. The owner's own
    history is wider: once a regular conversation has published the document, its older
    revisions are the owner's document too, and the Library already opens them.
    """
    if model.conversation_id is None:
        return sa.true()
    other = aliased(DeliverableRow)
    lineage = sa.func.coalesce(model.lineage_id, model.deliverable_id)
    return sa.exists().where(
        sa.or_(other.lineage_id == lineage, other.deliverable_id == lineage),
        # A workflow draft has no conversation and is not a publication by a regular chat.
        other.conversation_id.is_not(None),
        other.step_run_id.is_(None),
        ~_managed_target(other.conversation_id),
    )
