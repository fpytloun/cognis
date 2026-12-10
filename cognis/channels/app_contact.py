"""Native app transport for sender-owned, bounded agent contact.

Managed bindings and the channel outbox remain the lifecycle and retry owners.
Recipient APIs project only published transport messages, never execution
history. A delivery pins its optional recipient-main-chat session before I/O;
retries append the same idempotent event even after session rotation.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.channels.constants import (
    CHANNEL_RECIPIENT_MESSAGE_SOURCE,
    CHANNEL_TOOL_MESSAGE_SOURCE,
    MANAGED_CHANNEL_FINAL_SOURCE,
)
from cognis.core.artifact_inputs import is_deliverable_attachment, safe_attachment_metadata
from cognis.core.deliverable_presentation import assistant_deliverable_event
from cognis.core.document_people import (
    grant_person_on_send,
    person_share_target,
    revoked_person_refs,
)
from cognis.core.events import Event, EventType
from cognis.core.image_variants import avatar_image_url
from cognis.core.inbox import publish_notification, stage_notification
from cognis.core.message_envelope import message_metadata
from cognis.models.channel import InboundMessage
from cognis.models.session import SessionEvent, with_session_events_turn_id
from cognis.runtime_context import RuntimeAccessContext, scoped_runtime_context
from cognis.store import queries
from cognis.store.content_liveness import deliverable_row_is_readable
from cognis.store.models import (
    AppChannelDeliveryRow,
    AppContactBlockRow,
    ArtifactRecordRow,
    ChannelAccountRow,
    ChannelDeliveryOutboxRow,
    ChannelInboundLedgerRow,
    Conversation,
    InboxNotificationRow,
    ManagedChannelBinding,
    ManagedConversationLink,
    User,
)

# A managed channel agent's final is a message it sends the participant, so the
# documents it carries are shared like an explicit send.
logger = logging.getLogger(__name__)

_DOCUMENT_SHARING_SOURCES = frozenset(
    {CHANNEL_TOOL_MESSAGE_SOURCE, CHANNEL_RECIPIENT_MESSAGE_SOURCE, MANAGED_CHANNEL_FINAL_SOURCE}
)
# The agent is answering the participant: a turn runs or its reply is being delivered.
_WORKING_BINDING_STATES = frozenset({"processing", "delivery_pending"})
# A participant reply waiting for the running turn; "withdrawn" is one they deleted.
_HELD = "held"
_WITHDRAWN = "withdrawn"


class RecipientAccessRevoked(ValueError):
    """The owner revoked the recipient's access before anything was published."""


@dataclass(frozen=True)
class AppPublication:
    """A published app message and the attachments its recipient cannot open."""

    message_id: str
    withheld_refs: tuple[str, ...] = ()


async def _share_on_send(
    db: AsyncSession,
    sender_email: str,
    agent_id: str,
    recipient_email: str,
    attachments: list[dict[str, Any]],
    delivery_id: str,
) -> None:
    """Grant the recipient the sent documents, each under its lineage lock.

    A revoked grant is never reopened; that document stays withheld.
    """
    for attachment in attachments:
        target = await person_share_target(db, sender_email, attachment)
        if target is not None:
            await grant_person_on_send(
                db,
                owner_email=sender_email,
                agent_id=agent_id,
                kind=target[0],
                ref=target[1],
                principal_email=recipient_email,
                delivery_id=delivery_id,
            )


if TYPE_CHECKING:
    from cognis.channels.managed import ManagedChannelService
    from cognis.core.cluster_signals import ClusterSignalService
    from cognis.core.events import EventBus
    from cognis.core.session import SessionManager
    from cognis.core.session_cache import SessionCache
    from cognis.core.turn_scheduler import TurnScheduler
    from cognis.providers.registry import ProviderRegistry


class AppContactAttachment(BaseModel):
    """A delivered attachment, without sender-side grant metadata."""

    artifact_id: str
    filename: str
    href: str
    kind: str = "file"
    mime_type: str = "application/octet-stream"
    size_bytes: int = 0
    app_delivery_id: str | None = None


class AppContactDeliverable(BaseModel):
    """A sent deliverable revision; opening it applies normal document access."""

    deliverable_id: str
    lineage_id: str
    revision: int
    title: str | None = None
    format: str


async def _managed_contact_title(
    db: AsyncSession, binding: ManagedChannelBinding, agent_name: str
) -> str:
    link = await db.get(ManagedConversationLink, binding.link_id)
    source = await db.get(Conversation, link.target_conversation_id) if link else None
    return (
        (source.title if source else None)
        or (link.title if link else None)
        or f"Chat with {agent_name}"
    )[:200]


class AppContactMessage(BaseModel):
    """One participant-visible transport message."""

    id: str
    direction: Literal["incoming", "outgoing"]
    content: str
    occurred_at: datetime
    attachments: list[AppContactAttachment] = Field(default_factory=list)
    deliverables: list[AppContactDeliverable] = Field(default_factory=list)


class AppContactQueuedMessage(BaseModel):
    """A participant reply held until the agent finishes its current turn."""

    id: str
    content: str
    occurred_at: datetime


class AppContactView(BaseModel):
    """Recipient-only view; no controller, session, tool, or resource grants."""

    id: str
    conversation_id: str | None = None
    agent_name: str
    agent_avatar_url: str | None = None
    sender_email: str
    sender_disabled: bool = False
    title: str
    state: str
    expires_at: datetime | None = None
    can_reply: bool = False
    blocked: bool = False
    main_conversation_id: str | None = None
    messages: list[AppContactMessage] = Field(default_factory=list)
    working: bool = False
    queued: list[AppContactQueuedMessage] = Field(default_factory=list)


@dataclass(frozen=True)
class LiveExchange:
    """The sender-owned conversation answering an authorized participant right now."""

    owner_email: str
    conversation_id: str


async def working_contact_conversation_ids(
    db: AsyncSession, conversations: list[Conversation]
) -> set[str]:
    """Recipient contact rows whose exchange is answering them, as a sidebar activity state."""
    contacts: dict[str, tuple[str, str]] = {}
    for row in conversations:
        binding_id = (getattr(row, "context_data", None) or {}).get("app_contact_binding_id")
        if getattr(row, "context_type", None) == "web" and isinstance(binding_id, str):
            contacts[binding_id] = (row.conversation_id, row.user_email)
    if not contacts:
        return set()
    rows = await db.execute(
        select(ManagedChannelBinding.binding_id, ManagedChannelBinding.chat_id).where(
            ManagedChannelBinding.binding_id.in_(contacts),
            ManagedChannelBinding.channel_type == "web",
            ManagedChannelBinding.state.in_(_WORKING_BINDING_STATES),
            ManagedChannelBinding.active_route_key.is_not(None),
        )
    )
    return {
        contacts[binding_id][0]
        for binding_id, chat_id in rows.all()
        if contacts[binding_id][1] == chat_id
    }


class AppContactService:
    """Own local publication and recipient authorization, not agent execution."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        session_manager: SessionManager,
        providers: ProviderRegistry,
        event_bus: EventBus,
        managed_channels: ManagedChannelService,
        turn_scheduler: TurnScheduler,
        session_cache: SessionCache | None = None,
        cluster_signals: ClusterSignalService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._session_manager = session_manager
        self._providers = providers
        self._event_bus = event_bus
        self._managed_channels = managed_channels
        self._turn_scheduler = turn_scheduler
        self._session_cache = session_cache
        self._cluster_signals = cluster_signals
        # One signal task per exchange; a change during it causes exactly one more.
        self._change_tasks: dict[str, asyncio.Task[None]] = {}
        self._changed_again: set[str] = set()

    def schedule_change(self, binding_id: str) -> None:
        """Signal an exchange change without making turns or transactions wait for it."""
        if binding_id in self._change_tasks:
            self._changed_again.add(binding_id)
            return
        self._change_tasks[binding_id] = asyncio.create_task(
            self._signal_changes(binding_id), name=f"app-contact-change:{binding_id}"
        )

    async def _signal_changes(self, binding_id: str) -> None:
        try:
            while True:
                self._changed_again.discard(binding_id)
                try:
                    await self.notify_changed(binding_id)
                except Exception:
                    logger.warning(
                        "App contact change signal failed for binding %s",
                        binding_id,
                        exc_info=True,
                    )
                if binding_id not in self._changed_again:
                    return
        finally:
            self._change_tasks.pop(binding_id, None)

    async def stop(self) -> None:
        """Cancel pending change signals; open views re-read on reconnect."""
        tasks = list(self._change_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def deliver(self, delivery_id: str) -> AppPublication:
        """Publish an existing web outbox item exactly once to its recipient.

        Raises ``RecipientAccessRevoked`` without publishing anything when the owner
        revoked the recipient's access to an attachment before publication started.
        A revocation that lands later withholds only that attachment: the message is
        published, no grant is written, and the publication reports it.
        """
        async with self._session_factory() as db:
            outbox = await db.get(ChannelDeliveryOutboxRow, delivery_id)
            if outbox is None or outbox.channel_type != "web":
                raise ValueError("App delivery not found")
            account = await queries.get_channel_account(db, outbox.account_id)
            recipient = await db.get(User, outbox.chat_id)
            sender = await db.get(User, outbox.user_email)
            agent = await queries.get_agent(db, account.agent_id) if account else None
            if (
                account is None
                or not account.enabled
                or account.channel_type != "web"
                or account.user_email != outbox.user_email
                or agent is None
                or agent.status != "active"
                or recipient is None
                or not recipient.is_active
                or sender is None
                or not sender.is_active
                or sender.role == "viewer"
            ):
                raise ValueError("App destination unavailable")
            if await db.get(AppContactBlockRow, (recipient.email, sender.email)):
                raise ValueError("App contact is blocked by the recipient")
            projection = await db.get(AppChannelDeliveryRow, delivery_id)
            already_published = projection is not None and projection.published_at is not None
            binding = (
                await db.get(ManagedChannelBinding, outbox.managed_binding_id)
                if outbox.managed_binding_id
                else None
            )
            link = await db.get(ManagedConversationLink, binding.link_id) if binding else None
            if outbox.managed_binding_id and (
                binding is None
                or binding.channel_type != "web"
                or binding.chat_id != recipient.email
                or binding.sender_id != recipient.email
                or binding.user_email != sender.email
                or binding.account_id != account.account_id
                or link is None
                or link.target_agent_id != agent.agent_id
            ):
                raise ValueError("App managed route mismatch")
            shared = (
                agent.owner_email == recipient.email
                or (await queries.get_active_agent_grant(db, agent.agent_id, recipient.email))
                is not None
            )
            recipient_email = recipient.email
            sender_email = sender.email
            agent_id = agent.agent_id
            agent_owner = agent.owner_email
            agent_name = agent.display_name or agent.name
            text = outbox.fallback_text or ""
            attachments = list(outbox.attachments_json or [])
            # Explicit sends share the attached documents with the recipient; other app
            # traffic keeps delivery-scoped attachment access.
            shares_documents = (
                outbox.source_type in _DOCUMENT_SHARING_SOURCES and recipient_email != sender_email
            )
            if not already_published:
                from cognis.core.artifact_inputs import outbound_artifact_grant_is_valid

                for attachment in attachments:
                    artifact = await queries.get_artifact_record(
                        db, attachment.get("artifact_id", "")
                    )
                    if not await outbound_artifact_grant_is_valid(
                        db,
                        attachment=attachment,
                        artifact=artifact,
                        owner_email=sender_email,
                        # The route check above bound this channel to its participant.
                        channel_participant=(
                            recipient_email
                            if binding is not None
                            and outbox.source_type == MANAGED_CHANNEL_FINAL_SOURCE
                            else None
                        ),
                    ):
                        raise ValueError("App attachment is no longer available")
                # Refusal is possible only before the projection exists: from then on a
                # main-chat append may already be visible, so a later revocation
                # withholds that document instead.
                if (
                    projection is None
                    and shares_documents
                    and await revoked_person_refs(db, sender_email, recipient_email, attachments)
                ):
                    raise RecipientAccessRevoked(
                        "Recipient access to an app attachment was revoked"
                    )
            document_events = []
            for attachment in attachments:
                if is_deliverable_attachment(attachment):
                    document = await queries.get_deliverable(db, attachment["artifact_id"])
                    if document is None or not deliverable_row_is_readable(document):
                        raise ValueError("App attachment is no longer available")
                    # The recipient's chat shows the sent revision in the normal
                    # deliverable viewer; its revision bar reaches newer ones.
                    event = assistant_deliverable_event(document)
                    event.data["app_delivery_id"] = delivery_id
                    document_events.append(event)
            file_attachments = [
                attachment
                for attachment in attachments
                if not is_deliverable_attachment(attachment)
            ]
            needs_main = projection is None and binding is None and shared

        destination_conversation_id = None
        destination_session_id = None
        if needs_main:
            # Do not inherit the initiating turn's policy or executor identity.
            with scoped_runtime_context(
                user_email=recipient_email,
                agent_id=agent_id,
                agent_owner_email=agent_owner,
                access_context=RuntimeAccessContext(
                    user_email=recipient_email, agent_owner_email=agent_owner
                ),
            ):
                conversation = await self._session_manager.get_or_create_agent_direct_conversation(
                    user_email=recipient_email,
                    agent_id=agent_id,
                )
                if conversation.active_session_id:
                    destination_session_id = conversation.active_session_id
                else:
                    root = await self._session_manager.ensure_root_session(
                        conversation_id=conversation.conversation_id,
                        user_email=recipient_email,
                        agent_id=agent_id,
                        intention="Receive messages in the main conversation.",
                    )
                    destination_session_id = root.session_id
                destination_conversation_id = conversation.conversation_id

        async with self._session_factory() as db:
            # The channel outbox lease serializes publishers for this delivery.
            projection = await db.get(AppChannelDeliveryRow, delivery_id)
            if projection is None:
                if binding is not None or not shared:
                    # This is a recipient-facing index, not another agent runtime.
                    # The outbox lease owns one-shot creation; managed exchanges
                    # also lock their binding over metadata work, never I/O.
                    contact_id = binding.binding_id if binding else delivery_id
                    if binding is not None:
                        await db.get(
                            ManagedChannelBinding, binding.binding_id, with_for_update=True
                        )
                    contact = (
                        await db.execute(
                            select(Conversation).where(
                                Conversation.user_email == recipient_email,
                                Conversation.context_type == "web",
                                Conversation.context_ref == contact_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if contact is None:
                        contact = await queries.create_conversation(
                            db,
                            recipient_email,
                            agent_id,
                            "web",
                            context_ref=contact_id,
                            title=(
                                await _managed_contact_title(db, binding, agent_name)
                                if binding
                                else f"Message from {agent_name}"[:200]
                            ),
                            title_source="app_contact",
                            context_data={
                                "sender_email": sender_email,
                                "agent_name": agent_name,
                                "app_contact_binding_id": contact_id,
                            },
                        )
                    destination_conversation_id = contact.conversation_id
                # Last point where a revocation refuses the whole message.
                if shares_documents and await revoked_person_refs(
                    db, sender_email, recipient_email, attachments
                ):
                    raise RecipientAccessRevoked(
                        "Recipient access to an app attachment was revoked"
                    )
                projection = AppChannelDeliveryRow(
                    delivery_id=delivery_id,
                    recipient_email=recipient_email,
                    sender_agent_name=agent_name[:200],
                    binding_id=outbox.managed_binding_id,
                    destination_conversation_id=destination_conversation_id,
                    destination_session_id=destination_session_id,
                )
                db.add(projection)
                await db.commit()
            destination_conversation_id = projection.destination_conversation_id
            destination_session_id = projection.destination_session_id
            agent_name = projection.sender_agent_name

        if destination_session_id and not already_published:
            with scoped_runtime_context(
                user_email=recipient_email,
                agent_id=agent_id,
                agent_owner_email=agent_owner,
                access_context=RuntimeAccessContext(
                    user_email=recipient_email, agent_owner_email=agent_owner
                ),
            ):
                async with self._session_factory() as db:
                    destination = await queries.get_session_row(db, destination_session_id)
                if destination is None:
                    raise ValueError("App destination session unavailable")
                if not destination.intaris_session_id:
                    raise RuntimeError("Recipient event store session unavailable")
                appended = await self._providers.guardrails.record_events(
                    session_id=destination.intaris_session_id,
                    events=with_session_events_turn_id(
                        [
                            SessionEvent(
                                type="assistant_message",
                                timestamp=_utc(outbox.created_at),
                                data={
                                    "role": "assistant",
                                    "content": f"Message from {agent_name} on behalf of {sender_email}:\n\n{text}",
                                    "source": "app_contact",
                                    "channel": "web",
                                    "sender": sender_email,
                                    "untrusted": True,
                                    "message_metadata": message_metadata(
                                        ts=_utc(outbox.created_at),
                                        channel="web",
                                        sender=sender_email,
                                        untrusted=True,
                                    ),
                                    "app_delivery_id": delivery_id,
                                    "attachments": [
                                        {**attachment, "app_delivery_id": delivery_id}
                                        for attachment in safe_attachment_metadata(file_attachments)
                                    ],
                                },
                            ),
                            *document_events,
                        ],
                        None,
                    ),
                    idempotency_key=f"{destination.intaris_session_id}:app_contact:{delivery_id}",
                    user_email=recipient_email,
                    agent_id=agent_id,
                    agent_owner_email=sender_email,
                )
                if not appended.ok:
                    raise RuntimeError("Recipient message was not persisted")
            if self._session_cache is not None:
                await self._session_cache.invalidate_canonical(destination_session_id)

        now = datetime.now(UTC)
        contact_id = outbox.managed_binding_id or delivery_id
        href = (
            f"/chat/{destination_conversation_id}"
            if destination_conversation_id
            else f"/contacts/{contact_id}"
        )
        async with self._session_factory() as db:
            projection = await db.get(AppChannelDeliveryRow, delivery_id)
            assert projection is not None
            if shares_documents and projection.published_at is None:
                # Sharing commits with ``published_at``. The main-chat events were appended
                # just before, so a revocation that won a lineage lock since the admission
                # check cannot stop the message any more: that document is withheld (no
                # grant) and reported, exactly as if the owner revoked right after sharing.
                await _share_on_send(
                    db, sender_email, agent_id, recipient_email, attachments, delivery_id
                )
            withheld_refs = (
                tuple(await revoked_person_refs(db, sender_email, recipient_email, attachments))
                if shares_documents
                else ()
            )
            projection.published_at = projection.published_at or now
            inbox_id = f"inbox_app_{uuid.uuid5(uuid.NAMESPACE_URL, delivery_id).hex}"
            notification = None
            if not outbox.managed_binding_id and not destination_conversation_id:
                notification = await db.get(InboxNotificationRow, inbox_id)
            if (
                notification is None
                and not outbox.managed_binding_id
                and not destination_conversation_id
            ):
                notification = stage_notification(
                    db,
                    user_email=recipient_email,
                    kind="agent_contact",
                    title=f"Message from {agent_name}",
                    body=f"On behalf of {sender_email}. " + f"No return route.\n\n{text}",
                    href=href,
                )
                notification.notification_id = inbox_id
            if destination_conversation_id and not already_published:
                await queries.mark_conversation_unread(db, destination_conversation_id)
                contact = await db.get(Conversation, destination_conversation_id)
                if contact is not None:
                    contact.last_message_at = now
                    contact.updated_at = now
                if destination_session_id is None and not await db.scalar(
                    select(AppChannelDeliveryRow.delivery_id)
                    .where(
                        AppChannelDeliveryRow.destination_conversation_id
                        == destination_conversation_id,
                        AppChannelDeliveryRow.delivery_id != delivery_id,
                        AppChannelDeliveryRow.published_at.is_not(None),
                    )
                    .limit(1)
                ):
                    await queries.touch_sidebar_metadata_revision(db, recipient_email)
            await db.commit()
        await publish_notification(self._event_bus, notification)
        if destination_conversation_id:
            await self._publish_contact_change(destination_conversation_id, recipient_email)
        return AppPublication(message_id=delivery_id, withheld_refs=withheld_refs)

    async def view(self, contact_id: str, recipient_email: str) -> AppContactView:
        """Authorize an exact recipient and project delivered traffic only."""
        async with self._session_factory() as db:
            publications = list(
                (
                    await db.execute(
                        select(AppChannelDeliveryRow, ChannelDeliveryOutboxRow)
                        .join(ChannelDeliveryOutboxRow)
                        .where(
                            AppChannelDeliveryRow.recipient_email == recipient_email,
                            AppChannelDeliveryRow.published_at.is_not(None),
                            (
                                or_(
                                    AppChannelDeliveryRow.binding_id == contact_id,
                                    AppChannelDeliveryRow.delivery_id == contact_id,
                                )
                            ),
                        )
                        .order_by(
                            AppChannelDeliveryRow.published_at, AppChannelDeliveryRow.delivery_id
                        )
                    )
                ).all()
            )
            if not publications:
                raise LookupError("Contact not found")
            first, first_outbox = publications[0]
            account = await queries.get_channel_account(db, first_outbox.account_id)
            agent = await queries.get_agent(db, account.agent_id) if account else None
            if account is None or agent is None:
                raise LookupError("Contact not found")
            binding = (
                await db.get(ManagedChannelBinding, first.binding_id) if first.binding_id else None
            )
            blocked = await db.get(AppContactBlockRow, (recipient_email, first_outbox.user_email))
            recipient_conversation = (
                await db.get(Conversation, first.destination_conversation_id)
                if first.destination_conversation_id
                else None
            )
            title = (
                recipient_conversation.title
                if recipient_conversation and recipient_conversation.title
                else await _managed_contact_title(db, binding, first.sender_agent_name)
                if binding
                else "Message"
            )
            active = (
                binding is not None
                and binding.chat_id == recipient_email
                and binding.sender_id == recipient_email
                and binding.active_route_key is not None
                and _utc(binding.expires_at) > datetime.now(UTC)
                and account.enabled
                and agent.status == "active"
                and not blocked
            )
            # Replies close at expiry, but an admitted turn still answers and delivers.
            working = (
                binding is not None
                and binding.chat_id == recipient_email
                and binding.active_route_key is not None
                and binding.state in _WORKING_BINDING_STATES
                and not blocked
            )
            attachment_ids = {
                raw["artifact_id"]
                for _, outbound in publications
                for raw in (outbound.attachments_json or [])
                if isinstance(raw, dict) and isinstance(raw.get("artifact_id"), str)
            }
            # Older published outboxes did not carry the metadata required by chat previews.
            artifacts = {
                row.artifact_id: row
                for row in (
                    await db.scalars(
                        select(ArtifactRecordRow).where(
                            ArtifactRecordRow.artifact_id.in_(attachment_ids)
                        )
                    )
                )
            }
            messages = [
                AppContactMessage(
                    id=outbound.delivery_id,
                    direction="incoming",
                    content=outbound.fallback_text or "",
                    occurred_at=publication.published_at,
                    attachments=[
                        AppContactAttachment(
                            artifact_id=raw["artifact_id"],
                            filename=raw.get("filename") or raw["artifact_id"],
                            href=f"/api/v1/app-contacts/messages/{outbound.delivery_id}/attachments/{raw['artifact_id']}",
                            kind=artifacts[raw["artifact_id"]].kind
                            if raw["artifact_id"] in artifacts
                            else raw.get("kind") or "file",
                            mime_type=artifacts[raw["artifact_id"]].mime_type
                            if raw["artifact_id"] in artifacts
                            else raw.get("mime_type") or "application/octet-stream",
                            size_bytes=artifacts[raw["artifact_id"]].size_bytes
                            if raw["artifact_id"] in artifacts
                            else raw.get("size_bytes") or 0,
                            app_delivery_id=outbound.delivery_id,
                        )
                        for raw in (outbound.attachments_json or [])
                        if isinstance(raw, dict)
                        and isinstance(raw.get("artifact_id"), str)
                        and not is_deliverable_attachment(raw)
                    ],
                    deliverables=[
                        AppContactDeliverable(
                            deliverable_id=raw["artifact_id"], **raw["deliverable"]
                        )
                        for raw in (outbound.attachments_json or [])
                        if is_deliverable_attachment(raw)
                    ],
                )
                for publication, outbound in publications
            ]
            if binding is not None:
                inbound = (
                    (
                        await db.execute(
                            select(ChannelInboundLedgerRow).where(
                                ChannelInboundLedgerRow.binding_id == binding.binding_id,
                                ChannelInboundLedgerRow.sender_id == recipient_email,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                messages.extend(
                    AppContactMessage(
                        id=row.inbound_id,
                        direction="outgoing",
                        content=row.content,
                        occurred_at=row.occurred_at,
                    )
                    for row in inbound
                    if row.disposition not in {_HELD, _WITHDRAWN}
                )
                queued = [
                    AppContactQueuedMessage(
                        id=row.inbound_id, content=row.content, occurred_at=row.occurred_at
                    )
                    for row in sorted(
                        inbound, key=lambda row: (_utc(row.occurred_at), row.inbound_id)
                    )
                    if row.disposition == _HELD
                ]
            else:
                queued = []
            messages.sort(key=lambda message: (_utc(message.occurred_at), message.id))
            sender = await db.get(User, first_outbox.user_email)
            return AppContactView(
                sender_disabled=sender is not None and not sender.is_active,
                id=first.binding_id or first.delivery_id,
                conversation_id=first.destination_conversation_id,
                agent_name=agent.display_name or agent.name,
                agent_avatar_url=(
                    avatar_image_url(
                        agent.avatar_image_id, conversation_id=first.destination_conversation_id
                    )
                    if agent.avatar_image_id and first.destination_conversation_id
                    else avatar_image_url(agent.avatar_image_id, contact_id=first.delivery_id)
                    if agent.avatar_image_id
                    else agent.avatar_url
                ),
                sender_email=first_outbox.user_email,
                title=title,
                state=binding.state if binding else "one_shot",
                expires_at=binding.expires_at if binding else None,
                can_reply=bool(active),
                blocked=bool(blocked),
                main_conversation_id=(
                    first.destination_conversation_id if first.destination_session_id else None
                ),
                messages=messages,
                working=bool(working),
                queued=queued,
            )

    async def reply(
        self, contact_id: str, recipient_email: str, content: str, client_message_id: str
    ) -> str:
        """Route an authenticated participant reply through managed admission."""
        view = await self.view(contact_id, recipient_email)
        if not view.can_reply:
            raise ValueError("This contact no longer accepts replies")
        async with self._session_factory() as db:
            binding = await db.get(ManagedChannelBinding, contact_id)
            assert binding is not None
            recipient = await db.get(User, recipient_email)
            assert recipient is not None
            message = InboundMessage(
                channel_type="web",
                account_id=binding.account_id,
                sender_id=recipient_email,
                sender_name=recipient.name or recipient_email,
                chat_id=recipient_email,
                chat_type="direct",
                thread_id=binding.thread_key or None,
                message_id=f"app_reply_{uuid.uuid5(uuid.NAMESPACE_URL, contact_id + ':' + client_message_id).hex}",
                content=content,
                timestamp=datetime.now(UTC),
                platform_data={"app_binding_id": contact_id},
            )
            owner_email = binding.user_email
            link = await db.get(ManagedConversationLink, binding.link_id)
            assert link is not None
            agent_id = link.target_agent_id
        # The authenticated recipient is a participant, not the runtime owner.
        with scoped_runtime_context(
            user_email=owner_email,
            agent_id=agent_id,
            access_context=RuntimeAccessContext(
                user_email=owner_email,
                agent_owner_email=owner_email,
            ),
        ):
            admission = await self._managed_channels.admit_inbound(message, user_email=owner_email)
            if admission is None:
                raise ValueError("This contact no longer accepts replies")
            if not isinstance(admission, bool):
                error = await self._managed_channels.submit_participant_admission(
                    message, admission
                )
                if error is not None:
                    raise ValueError(error.message)
        self.schedule_change(contact_id)
        return "accepted"

    async def withdraw_queued(self, contact_id: str, recipient_email: str, message_id: str) -> None:
        """Delete the participant's held reply before the agent receives it."""
        async with self._session_factory() as db:
            binding = await db.get(ManagedChannelBinding, contact_id, with_for_update=True)
            if (
                binding is None
                or binding.channel_type != "web"
                or binding.chat_id != recipient_email
                or binding.sender_id != recipient_email
            ):
                raise LookupError("Contact not found")
            held = (
                await db.execute(
                    select(ChannelInboundLedgerRow)
                    .where(
                        ChannelInboundLedgerRow.inbound_id == message_id,
                        ChannelInboundLedgerRow.binding_id == contact_id,
                        ChannelInboundLedgerRow.sender_id == recipient_email,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if held is None:
                raise LookupError("Queued message not found")
            if held.disposition != _HELD:
                raise ValueError("The agent already received this message")
            held.disposition = _WITHDRAWN
            link = await db.get(ManagedConversationLink, binding.link_id)
            owner_email = binding.user_email
            agent_id = link.target_agent_id if link is not None else None
            await db.commit()
        # A FIFO admission that selected this reply fails its fence; admit the next one so
        # the remaining replies never stall behind a withdrawn one.
        with scoped_runtime_context(
            user_email=owner_email,
            agent_id=agent_id,
            access_context=RuntimeAccessContext(
                user_email=owner_email, agent_owner_email=owner_email
            ),
        ):
            await self._managed_channels.submit_next_held(contact_id)
        self.schedule_change(contact_id)

    async def live_exchange(self, contact_id: str, recipient_email: str) -> LiveExchange | None:
        """Locate the sender conversation currently answering this exact participant."""
        async with self._session_factory() as db:
            binding = await db.get(ManagedChannelBinding, contact_id)
            if (
                binding is None
                or binding.channel_type != "web"
                or binding.chat_id != recipient_email
                or binding.active_route_key is None
                or binding.state not in _WORKING_BINDING_STATES
            ):
                return None
            if await db.get(AppContactBlockRow, (recipient_email, binding.user_email)) is not None:
                return None
            link = await db.get(ManagedConversationLink, binding.link_id)
            if link is None:
                return None
            return LiveExchange(
                owner_email=link.user_email, conversation_id=link.target_conversation_id
            )

    async def notify_changed(self, binding_id: str) -> None:
        """Tell the participant's open views that their exchange changed."""
        async with self._session_factory() as db:
            destination = (
                await db.execute(
                    select(
                        AppChannelDeliveryRow.destination_conversation_id,
                        AppChannelDeliveryRow.recipient_email,
                    )
                    .where(
                        AppChannelDeliveryRow.binding_id == binding_id,
                        AppChannelDeliveryRow.published_at.is_not(None),
                        AppChannelDeliveryRow.destination_conversation_id.is_not(None),
                    )
                    .limit(1)
                )
            ).first()
        if destination is not None:
            await self._publish_contact_change(destination[0], destination[1])

    async def _publish_contact_change(self, conversation_id: str, recipient_email: str) -> None:
        """Refresh the recipient's row and open contact view on every controller."""
        await self._event_bus.publish(
            Event(
                type=EventType.CONVERSATION_UPDATED,
                data={"conversation_id": conversation_id, "user_email": recipient_email},
            )
        )
        if self._cluster_signals is not None:
            from cognis.core.cluster_signals import ClusterSignalKind, ClusterSignalScope

            await self._cluster_signals.publish(
                ClusterSignalKind.SIDEBAR_CHANGED,
                scope=ClusterSignalScope(
                    conversation_id=conversation_id,
                    owner_token=self._cluster_signals.owner_token(recipient_email),
                ),
                revision=uuid.uuid4().hex,
            )

    async def end(self, contact_id: str, recipient_email: str, *, block: bool) -> None:
        """Refuse this exchange, optionally refusing future sender contact."""
        view = await self.view(contact_id, recipient_email)
        async with self._session_factory() as db:
            if block and not await db.get(AppContactBlockRow, (recipient_email, view.sender_email)):
                db.add(
                    AppContactBlockRow(
                        recipient_email=recipient_email, sender_email=view.sender_email
                    )
                )
            await db.commit()
        if view.expires_at is not None:
            await self._managed_channels.end_app_contact(
                binding_id=contact_id, recipient_email=recipient_email
            )
            self.schedule_change(contact_id)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def observe_app_recipient(
    db: AsyncSession, *, accounts: list[ChannelAccountRow], user_email: str, query: str
) -> None:
    """Resolve an exact active user without exposing a browsable user directory."""
    from sqlalchemy import func

    if "@" not in query:
        return
    recipient = (
        await db.execute(
            select(User).where(
                func.lower(User.email) == query.strip().lower(), User.is_active.is_(True)
            )
        )
    ).scalar_one_or_none()
    if recipient is None:
        return
    if await db.get(AppContactBlockRow, (recipient.email, user_email)) is not None:
        return
    for account in accounts:
        if account.channel_type != "web" or not account.enabled:
            continue
        await queries.upsert_channel_observed_target(
            db,
            user_email=user_email,
            account_id=account.account_id,
            channel_type="web",
            chat_id=recipient.email,
            sender_id=recipient.email,
            chat_kind="direct",
            display_name=recipient.name or recipient.email,
        )
    await db.commit()
