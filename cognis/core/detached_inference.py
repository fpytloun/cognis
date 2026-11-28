"""Text-only requests over a conversation's own context, outside any turn.

A detached request is the conversation's direct-chat request (prompt, tools,
projection, cache markers) with one instruction appended as the final user
message. It never runs hooks, records events, or executes tool calls, and it
never acquires or cancels the conversation's turn.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from cognis.core.agent_loop import (
    AgentLoop,
    StepContext,
    StepInterrupted,
    direct_chat_inference_contract,
)
from cognis.core.agent_profiles import resolve_conversation_agent_profile
from cognis.core.compaction import (
    LiveSummaryRequest,
    PrepareSummaryRequest,
    SummaryPreparationFailed,
)
from cognis.core.compaction.publication import CompactionOwnershipLost
from cognis.core.direct_turn_runtime import StaleDirectTurnOwner
from cognis.core.external_managed_policy import restrict_external_memory_policy
from cognis.core.inference_preparation import AuxiliaryInference
from cognis.core.json_utils import extract_visible_text_from_response
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationModel, SessionModel
from cognis.providers.llm.execution import PreparedInference
from cognis.providers.memory.policy import resolve_memory_policy

logger = logging.getLogger(__name__)


async def prepare_detached_inference(
    *,
    agent_loop: AgentLoop,
    runtime_factory: Callable[..., Awaitable[Any]],
    conversation: ConversationModel,
    session: SessionModel,
    agent: AgentDefinition,
    snapshot: Any,
    instruction: str,
) -> AuxiliaryInference:
    """Prepare the conversation's request from ``snapshot`` with ``instruction`` appended."""

    runtime = await runtime_factory(
        agent,
        conversation.user_email,
        conversation_id=conversation.conversation_id,
        prepare_only=True,
    )
    try:
        profile = resolve_conversation_agent_profile(agent, session, conversation)
        step, surface = direct_chat_inference_contract(conversation.context.platform_data or {})
        ctx = StepContext(
            step_definition=step,
            controller_tool_surface=surface,
            interaction_mode="step_requests",
            session=session.model_copy(deep=True),
            conversation=conversation.model_copy(deep=True),
            agent=agent.model_copy(deep=True),
            user_message="",
            tool_registry=runtime.tool_registry,
            executor_environment=runtime.executor_environment,
            executor_pool=runtime.executor_pool,
            refresh_executor_pool=runtime.refresh_executor_pool,
            active_executor_id=runtime.active_executor_id,
            memory_policy=restrict_external_memory_policy(
                resolve_memory_policy(agent, profile),
                conversation.context,
            ),
        )
        prepared: AuxiliaryInference = await agent_loop.prepare_handoff_inference(
            ctx, snapshot, instruction
        )
        return prepared
    finally:
        await asyncio.shield(runtime.cleanup())


def detached_summary_request(
    *,
    providers: Any,
    prepare: Callable[[], Awaitable[AuxiliaryInference]],
    session: SessionModel,
) -> PrepareSummaryRequest:
    """Return the preparer of a compaction summary over the conversation's detached request.

    Compaction runs the preparer inside its owned, bounded attempt. Ordinary
    preparation failures become ``SummaryPreparationFailed``, so compaction
    takes its fallback policy; interruption and ownership errors propagate.
    Tool calls in the answer are never executed; only its visible text is used.
    """

    async def prepare_summary_request() -> LiveSummaryRequest:
        try:
            prepared = await prepare()
        except (StepInterrupted, CompactionOwnershipLost, StaleDirectTurnOwner):
            raise
        except Exception as exc:
            raise SummaryPreparationFailed(
                f"Compaction request preparation failed: {type(exc).__name__}"
            ) from exc
        request_kwargs = dict(prepared.request_kwargs)
        if hasattr(providers.llm, "inference_recovery"):
            # Like the live call: the service sends this prepared request as is
            # instead of copying the whole transcript on the event loop.
            prepared_kwargs = {**request_kwargs, "tools": prepared.tools}

            async def prepare_candidate(_candidate: Any) -> PreparedInference:
                return PreparedInference(prepared.messages, prepared_kwargs, None)

            request_kwargs["cognis_prepare_candidate"] = prepare_candidate

        async def summarize() -> str:
            response = await providers.llm.generate(
                prepared.messages,
                tools=prepared.tools,
                model=prepared.model,
                provider_id=prepared.provider_id,
                task_type="compaction",
                acting_user_email=session.user_email,
                cognis_session_id=session.session_id,
                cognis_conversation_id=session.conversation_id,
                cognis_agent_id=session.agent_id,
                **request_kwargs,
            )
            return extract_visible_text_from_response(response)

        return LiveSummaryRequest(
            summarize=summarize,
            model=prepared.model,
            provider_id=prepared.provider_id,
            prompt_budget_tokens=prepared.prompt_budget_tokens,
        )

    return prepare_summary_request
