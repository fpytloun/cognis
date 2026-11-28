"""Scripted document-chat agent for the disposable Rich coffee fixture.

The real ``DocumentChat`` service admits reader messages and runs the agent's
document tools; only the model is replaced by a fixed script keyed on the
reader's words, so browser tests need no inference.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.core.document_chat_policy import (
    DOCUMENT_ACTION_RUN,
    DOCUMENT_READ,
    DOCUMENT_REVISE,
    DOCUMENT_SOURCE_WRITE,
)
from cognis.models.document_chat import DocumentChatItem
from cognis.models.tool import ToolCall
from cognis.store.direct_turns import DirectTurnPayloadV1, DirectTurnStatus, DirectTurnStore
from cognis.store.models import Agent, Conversation, DirectTurnRequestRow

CHAT_DECLARATION = {
    "agent": "producer",
    "greeting": "Hi, I'm the barista. Ask about your beans or let me check the ledger.",
    "suggestions": ["How fresh are my beans?", "Check the ledger for 250 g"],
    "allow_revisions": True,
    "actions": ["check"],
}


class ScriptedChat:
    """A scheduler and transcript pair whose 'model' follows a fixed script."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        finish_action: Callable[[], Awaitable[None]],
    ) -> None:
        self.factory, self.finish_action = factory, finish_action
        self.store = DirectTurnStore(factory)
        self.items: dict[str, list[DocumentChatItem]] = {}
        self.tools: Any = None
        self.tasks: set[asyncio.Task[None]] = set()

    async def transcript(self, conversation: Conversation, agent: Agent) -> list[DocumentChatItem]:
        return list(self.items.get(conversation.conversation_id, []))

    async def submit_turn(self, conversation_id: str, content: str, **kwargs: Any) -> None:
        async with self.factory() as db:
            conversation = await db.get(Conversation, conversation_id)
            assert conversation is not None
        admitted = await self.store.admit(
            conversation_id=conversation_id,
            session_id=None,
            agent_id=conversation.agent_id,
            user_id=kwargs["user_email"],
            idempotency_scope=kwargs["idempotency_scope"],
            idempotency_key=kwargs["idempotency_key"],
            payload=DirectTurnPayloadV1(
                content=content,
                attachments=kwargs["attachments"],
                metadata={"user_message_metadata": kwargs["user_message_metadata"]},
            ).model_dump(mode="json"),
            transaction_participant=kwargs["admission_transaction_participant"],
        )
        self.items.setdefault(conversation_id, []).append(
            DocumentChatItem(id=uuid4().hex, kind="message", role="user", content=content)
        )
        task = asyncio.create_task(
            self._reply(
                conversation_id, content, admitted.request.request_id, admitted.request.turn_id
            )
        )
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _reply(
        self, conversation_id: str, content: str, request_id: str, turn_id: str
    ) -> None:
        await asyncio.sleep(0.4)
        text = content.lower()
        transcript = self.items[conversation_id]
        if "ledger" in text:
            result = await self._tool(
                conversation_id,
                turn_id,
                DOCUMENT_ACTION_RUN,
                {"action": "check", "inputs": {"grams": 250}},
            )
            transcript.append(self._event("action", result))
            await self.finish_action()
            reply = "I checked the ledger: **250 g** delivered is now recorded."
        elif "price" in text:
            # Correct a declared data source: read its head, then write against it.
            read = await self._tool(
                conversation_id, turn_id, DOCUMENT_READ, {"part": "source", "source": "history"}
            )
            result = await self._tool(
                conversation_id,
                turn_id,
                DOCUMENT_SOURCE_WRITE,
                {
                    "source": "history",
                    "expected_head": read["head"],
                    "summary": "Corrected the price of purchase 2",
                    "edits": [
                        {
                            "old_string": "2,2026-11-02T12:00:00Z,Beta,500,20\n",
                            "new_string": "2,2026-11-02T12:00:00Z,Beta,500,18\n",
                        }
                    ],
                },
            )
            transcript.append(self._event("source", {**result, "label": result["source"]}))
            reply = "Done: purchase 2 now costs **18**."
        elif "rename" in text or "title" in text:
            result = await self._tool(
                conversation_id,
                turn_id,
                DOCUMENT_REVISE,
                {
                    "summary": "Renamed the dashboard",
                    "edits": [
                        {
                            "old_string": "Coffee inventory",
                            "new_string": "Barista's coffee inventory",
                            "replace_all": True,
                        }
                    ],
                },
            )
            transcript.append(self._event("revised", result))
            reply = "Done, the dashboard is now called *Barista's coffee inventory*."
        else:
            reply = (
                "Your beans are **fresh**: the newest bag was roasted 9 days ago.\n\n"
                "- Alpha: best this week\n- Beta: open next"
            )
        transcript.append(
            DocumentChatItem(id=uuid4().hex, kind="message", role="assistant", content=reply)
        )
        async with self.factory() as db:
            await db.execute(
                update(DirectTurnRequestRow)
                .where(DirectTurnRequestRow.request_id == request_id)
                .values(status=DirectTurnStatus.COMPLETED.value)
            )
            await db.commit()

    async def _tool(
        self, conversation_id: str, turn_id: str, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        call = ToolCall(call_id=f"call_{uuid4().hex}", name=name, arguments=arguments)
        result = await self.tools.handle(call, conversation_id, turn_id)
        parsed = json.loads(result.output)
        assert not result.is_error, parsed
        return parsed

    @staticmethod
    def _event(kind: str, result: dict[str, Any]) -> DocumentChatItem:
        return DocumentChatItem(
            id=uuid4().hex,
            kind="event",
            event=kind,  # type: ignore[arg-type]
            label=result.get("label") or result.get("summary"),
            revision=result.get("revision"),
            status="completed",
        )

    async def close(self) -> None:
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
