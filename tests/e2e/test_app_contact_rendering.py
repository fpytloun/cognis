"""Real recipient/browser coverage for published app-channel attachments."""

from __future__ import annotations

import io
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from PIL import Image, ImageDraw
from playwright.async_api import async_playwright, expect
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cognis.channels.app_contact import AppContactService
from cognis.channels.managed import managed_route_key
from cognis.core.artifact_inputs import authorize_outbound_artifact_refs_in_session
from cognis.core.events import EventBus
from cognis.core.session import SessionManager
from cognis.models.session import SessionEvent
from cognis.providers.auth.jwt import JWTAuthProvider
from cognis.providers.guardrails.intaris import IntarisProvider
from cognis.runtime_context import scoped_runtime_context
from cognis.store import queries
from cognis.store.models import (
    Agent,
    AppChannelDeliveryRow,
    ArtifactRecordRow,
    ChannelDeliveryOutboxRow,
    Conversation,
    ManagedChannelBinding,
)
from tests.e2e.conftest import E2EStack

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("COGNIS_E2E_SERVE_UI") != "1",
        reason="Requires the built UI served by the isolated browser fixture.",
    ),
]


async def test_app_contact_uses_normal_attachments_in_real_browser(e2e_stack: E2EStack) -> None:
    stack = e2e_stack
    assert stack.log_dir is not None
    root = stack.log_dir.parent / "cognis"
    engine = create_async_engine(f"sqlite+aiosqlite:///{root / 'cognis.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    auth = JWTAuthProvider(root / "keys/private.pem", root / "keys/public.pem")
    intaris = IntarisProvider(stack.intaris_upstream_url, auth)
    providers = SimpleNamespace(guardrails=intaris)
    manager = SessionManager(factory, providers, None)
    service = AppContactService(
        session_factory=factory,
        session_manager=manager,
        providers=providers,
        event_bus=EventBus(),
        managed_channels=None,
        turn_scheduler=None,
    )
    recipient = f"recipient-{uuid4().hex[:10]}@example.com"
    shared_recipient = f"shared-{uuid4().hex[:10]}@example.com"
    password = uuid4().hex
    agent_id = stack.e2e_agent_id
    owner = stack.admin_email
    prefix = uuid4().hex[:12]
    inline = os.environ.get("COGNIS_APP_CONTACT_BEFORE") != "1"
    output = Path(
        os.environ.get(
            "COGNIS_APP_CONTACT_CAPTURES", str(root.parent / "contact-rendering-captures")
        )
    ).resolve()
    output.mkdir(parents=True, exist_ok=True)
    headers = stack.admin_headers()
    try:
        async with httpx.AsyncClient(base_url=stack.cognis_url, headers=headers) as client:
            for email in (recipient, shared_recipient):
                response = await client.post(
                    "/api/v1/admin/users",
                    json={
                        "email": email,
                        "password": password,
                        "name": "Contact recipient",
                    },
                )
                response.raise_for_status()
            image = Image.new("RGB", (640, 360), "#123047")
            drawing = ImageDraw.Draw(image)
            drawing.rounded_rectangle((40, 40, 600, 320), radius=24, fill="#58b9a8")
            drawing.text((80, 160), "Delivered attachment", fill="#123047", font_size=32)
            image_bytes = io.BytesIO()
            image.save(image_bytes, format="PNG")
            avatar = await client.post(
                "/api/v1/images/upload",
                files={
                    "file": ("avatar.png", image_bytes.getvalue(), "image/png"),
                },
            )
            avatar.raise_for_status()
            updated_agent = await client.put(
                f"/api/v1/agents/{agent_id}",
                json={"avatar_image_id": avatar.json()["image_id"]},
            )
            updated_agent.raise_for_status()
            attachments = []
            for filename, content, mime in (
                ("design.png", image_bytes.getvalue(), "image/png"),
                ("notes.txt", b"Delivered notes: Tuesday at 10:00.", "text/plain"),
            ):
                response = await client.post(
                    "/api/v1/artifacts/upload",
                    files={
                        "file": (filename, content, mime),
                    },
                )
                response.raise_for_status()
                attachments.append(response.json())
            async with factory() as db:
                agent = await db.get(Agent, agent_id)
                assert agent is not None
                agent_name = agent.display_name or agent.name
                source = await queries.create_conversation(
                    db, owner, agent_id, "web", title="Sender workspace"
                )
                source_session = await queries.create_session(
                    db, conversation_id=source.conversation_id, user_email=owner, agent_id=agent_id
                )
                await queries.create_channel_account(
                    db,
                    account_id=f"app-{prefix}",
                    channel_type="web",
                    display_name="App",
                    agent_id=agent_id,
                    user_email=owner,
                )
                for attachment in attachments:
                    row = await db.get(ArtifactRecordRow, attachment["artifact_id"])
                    assert row is not None
                    row.status = "attached"
                    row.conversation_id = source.conversation_id
                    row.session_id = source_session.session_id
                await queries.create_agent_grant(
                    db,
                    agent_id=agent_id,
                    grantee_user_email=shared_recipient,
                    executor_scope="grantee_executor",
                    granted_by=owner,
                )
                await db.commit()
            ids: dict[str, str] = {}
            conversations: dict[str, str] = {}
            for label, email, managed in (
                ("one-shot", recipient, False),
                ("managed", recipient, True),
                ("legacy", recipient, False),
                ("shared", shared_recipient, False),
            ):
                delivery_id = f"cdel_{uuid4().hex}"
                async with factory() as db:
                    binding = None
                    if managed:
                        target = await queries.create_conversation(
                            db, owner, agent_id, "agent_work", title="October exchange"
                        )
                        target_session = await queries.create_session(
                            db,
                            conversation_id=target.conversation_id,
                            user_email=owner,
                            agent_id=agent_id,
                        )
                        link = await queries.create_managed_conversation_link(
                            db,
                            user_email=owner,
                            controller_agent_id=agent_id,
                            controller_conversation_id=source.conversation_id,
                            controller_session_id=source_session.session_id,
                            target_agent_id=agent_id,
                            target_conversation_id=target.conversation_id,
                            target_session_id=target_session.session_id,
                            title="October exchange",
                            kind="channel",
                            completion_policy="explicit",
                        )
                        binding = ManagedChannelBinding(
                            link_id=link.link_id,
                            user_email=owner,
                            account_id=f"app-{prefix}",
                            channel_type="web",
                            chat_id=email,
                            sender_id=email,
                            thread_key="",
                            active_route_key=managed_route_key(owner, f"app-{prefix}", email, None),
                            state="waiting_external",
                            expires_at=datetime.now(UTC) + timedelta(hours=1),
                            objective="Private sender objective",
                        )
                        db.add(binding)
                        await db.flush()
                    outbox = ChannelDeliveryOutboxRow(
                        delivery_id=delivery_id,
                        user_email=owner,
                        conversation_id=source.conversation_id,
                        source_type="channel_tool",
                        channel_type="web",
                        account_id=f"app-{prefix}",
                        chat_id=email,
                        fallback_text="**Delivered message**\n\n- Image preview\n- File preview",
                        status="pending",
                        managed_binding_id=binding.binding_id if binding else None,
                    )
                    db.add(outbox)
                    await db.flush()
                    outbox.attachments_json = await authorize_outbound_artifact_refs_in_session(
                        db,
                        attachments,
                        user_email=owner,
                        conversation_id=source.conversation_id,
                    )
                    await db.commit()
                await service.deliver(delivery_id)
                async with factory() as db:
                    publication = await db.get(AppChannelDeliveryRow, delivery_id)
                    assert publication is not None
                    conversations[label] = publication.destination_conversation_id
                    ids[label] = binding.binding_id if binding else delivery_id
                    if label in {"legacy", "managed"}:
                        publication.created_at = datetime(2026, 10, 10, 12, tzinfo=UTC)
                        publication.published_at = datetime(2026, 10, 10, 12, tzinfo=UTC)
                        outbox = await db.get(ChannelDeliveryOutboxRow, delivery_id)
                        assert outbox is not None
                        outbox.created_at = datetime(2026, 10, 10, 12, tzinfo=UTC)
                        outbox.attachments_json = [
                            {"artifact_id": item["artifact_id"], "filename": item["filename"]}
                            for item in attachments
                        ]
                    if label == "legacy":
                        publication.destination_conversation_id = None
                        publication.destination_session_id = None
                    await db.commit()
            async with factory() as db:
                contact_conversation = await db.get(Conversation, conversations["one-shot"])
                assert contact_conversation is not None
                assert contact_conversation.last_read_at is None
                assert await queries.get_active_agent_grant(db, agent_id, recipient) is None
            with scoped_runtime_context(user_email=owner, agent_id=agent_id):
                normal = await manager.get_or_create_agent_direct_conversation(
                    user_email=owner, agent_id=agent_id
                )
                normal_session = await manager.ensure_root_session(
                    conversation_id=normal.conversation_id,
                    user_email=owner,
                    agent_id=agent_id,
                    intention="Compare normal assistant attachment rendering.",
                )
                await intaris.record_events(
                    normal_session.intaris_session_id,
                    [
                        SessionEvent(
                            type="assistant_message",
                            timestamp=datetime.now(UTC),
                            data={
                                "role": "assistant",
                                "content": "**Normal assistant message**",
                                "attachments": attachments,
                            },
                        )
                    ],
                )
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            page = None
            try:
                for mobile in (False, True):
                    context = await browser.new_context(
                        viewport={
                            "width": 390 if mobile else 1365,
                            "height": 844 if mobile else 980,
                        },
                        is_mobile=mobile,
                        has_touch=mobile,
                    )
                    page = await context.new_page()
                    page.on(
                        "response",
                        lambda response: (
                            logging.getLogger(__name__).warning(
                                "Browser HTTP failure status=%s path=%s",
                                response.status,
                                urlsplit(response.url).path,
                            )
                            if response.status >= 400
                            else None
                        ),
                    )
                    response = await context.request.post(
                        f"{stack.cognis_url}/api/auth/login",
                        data={"email": recipient, "password": password},
                    )
                    assert response.ok
                    for label in ("one-shot", "managed", "legacy"):
                        await page.goto(f"{stack.cognis_url}/contacts/{ids[label]}")
                        chat = page.get_by_test_id("app-contact-chat")
                        await expect(
                            chat.get_by_text("Delivered message", exact=True)
                        ).to_be_visible()
                        agent_avatar = chat.get_by_role("img", name=agent_name, exact=True)
                        await expect(agent_avatar.first).to_be_visible()
                        for avatar_element in await agent_avatar.all():
                            await expect(avatar_element).to_have_js_property("complete", True)
                            if inline:
                                assert await avatar_element.evaluate(
                                    "(image) => image.complete && image.naturalWidth > 0"
                                )
                        await expect(chat.get_by_text("Loading conversation…")).to_have_count(0)
                        if inline:
                            image_button = chat.get_by_role(
                                "button", name="View design.png", exact=True
                            )
                            await expect(image_button).to_be_visible()
                            await expect(image_button.locator("img")).to_have_js_property(
                                "complete", True
                            )
                            await expect(
                                chat.get_by_role("button", name="Preview notes.txt")
                            ).to_be_visible()
                            assert await image_button.locator("img").evaluate(
                                "(image) => image.complete && image.naturalWidth === 640"
                            )
                            await image_button.click()
                            await expect(
                                page.get_by_role("dialog", name="design.png")
                            ).to_be_visible()
                            full_image = page.get_by_role("dialog", name="design.png").get_by_role(
                                "img", name="design.png", exact=True
                            )
                            await expect(full_image).to_have_js_property("complete", True)
                            assert await full_image.evaluate(
                                "(image) => image.naturalWidth === 640"
                            )
                            await expect(
                                page.get_by_role("dialog").locator("img").first
                            ).to_be_visible()
                            await page.screenshot(
                                path=str(
                                    output
                                    / f"{label}-{'phone' if mobile else 'desktop'}-lightbox.png"
                                )
                            )
                            await page.keyboard.press("Escape")
                            await chat.get_by_role("button", name="Preview notes.txt").click()
                            await expect(
                                page.get_by_text("Delivered notes: Tuesday at 10:00.")
                            ).to_be_visible()
                            await page.keyboard.press("Escape")
                        else:
                            await expect(
                                chat.get_by_role("button", name="Download design.png")
                            ).to_be_visible()
                            await expect(
                                chat.get_by_role("button", name="View design.png")
                            ).to_have_count(0)
                        await page.evaluate(
                            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
                        )
                        await page.screenshot(
                            path=str(output / f"{label}-{'phone' if mobile else 'desktop'}.png")
                        )
                        assert await page.evaluate(
                            "document.documentElement.scrollWidth <= innerWidth"
                        )
                        await expect(chat.get_by_text("Private sender objective")).to_have_count(0)
                    denied = await context.request.get(
                        f"{stack.cognis_url}/api/v1/agents/{agent_id}"
                    )
                    assert denied.status == 403
                    denied = await context.request.get(
                        f"{stack.cognis_url}/api/v1/artifacts/{attachments[0]['artifact_id']}/revisions"
                    )
                    assert denied.status == 404
                    if inline:
                        for email, conversation_id, label in (
                            (shared_recipient, conversations["shared"], "shared-main"),
                            (owner, normal.conversation_id, "normal-assistant"),
                        ):
                            comparison = await browser.new_context(
                                viewport={
                                    "width": 390 if mobile else 1365,
                                    "height": 844 if mobile else 980,
                                },
                                is_mobile=mobile,
                                has_touch=mobile,
                            )
                            page = await comparison.new_page()
                            login = await comparison.request.post(
                                f"{stack.cognis_url}/api/auth/login",
                                data={
                                    "email": email,
                                    "password": stack.admin_password
                                    if email == owner
                                    else password,
                                },
                            )
                            assert login.ok
                            await page.goto(f"{stack.cognis_url}/chat/{conversation_id}")
                            image_button = page.get_by_role(
                                "button", name="View design.png", exact=True
                            )
                            await expect(image_button).to_be_visible()
                            await expect(image_button.locator("img")).to_have_js_property(
                                "complete", True
                            )
                            await expect(
                                page.get_by_role("button", name="Preview notes.txt")
                            ).to_be_visible()
                            assert await image_button.locator("img").evaluate(
                                "(image) => image.complete && image.naturalWidth === 640"
                            )
                            await page.screenshot(
                                path=str(output / f"{label}-{'phone' if mobile else 'desktop'}.png")
                            )
                            await comparison.close()
                    await context.close()
            except BaseException:
                if page is not None and not page.is_closed():
                    await page.screenshot(path=str(output / "FAILED-partial.png"), full_page=True)
                raise
            finally:
                await browser.close()
    finally:
        await engine.dispose()
