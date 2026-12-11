"""Contract tests for API response models.

Stage 20+ refactors occasionally drifted the shape between the DB
producers and the API response models (e.g. ``StepRunResponse.todos``
was typed ``dict`` while every producer wrote ``list[dict]``).

These tests pin the canonical shapes so future changes either update the
tests or immediately fail in CI.
"""

from __future__ import annotations

import json
import re
import types
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from cognis.api.chat_v2.schemas import (
    AssistantDeliverableTimelineItem,
    BackgroundToolCallV2Response,
    ErrorTimelineItem,
    HandoffTimelineItem,
    MessageAdmissionV2Response,
    MessageTimelineItem,
    RecapArtifact,
    RetryProviderOptionsResponse,
    RuntimeActiveTurn,
    SendMessageV2Request,
    SendMessageV2Response,
    TaskTimelineItem,
    WorkArtifact,
    WorkDeliverable,
)
from cognis.api.chat_v2.sync import conversation_summary_from_row
from cognis.api.models import (
    AgentGrantResponse,
    AgentResponse,
    AgentSkillUsageResponse,
    BackgroundCommandDetailResponse,
    BackgroundWorkActionResponse,
    BackgroundWorkItemResponse,
    ContextWindowPreviewRequest,
    ContextWindowPreviewResponse,
    ConversationCreateRequest,
    ConversationOpenRequest,
    ConversationResolveRequest,
    ConversationResponse,
    CreateScheduleRequest,
    CursorPage,
    DeliverableResponse,
    EffectiveToolItemResponse,
    ExecutorTokenResponse,
    HandoffLinkRequest,
    HandoffLinkResponse,
    IntarisSessionDetailResponse,
    LLMProviderRequest,
    LLMProviderUpdateRequest,
    ModelRoutingEntry,
    ModelRoutingResponse,
    NavigationSummaryResponse,
    OnboardingStateResponse,
    PendingPauseResponse,
    ProjectTaskSummaryResponse,
    ProviderMonitorResponse,
    ScheduleResponse,
    SkillResponse,
    SkillVersionResponse,
    StepProfileResponse,
    StepResponseRequest,
    StepRunResponse,
    TaskCreateRequest,
    TaskRerunResponse,
    TaskResponse,
    TaskUpdateRequest,
    ToolClassificationActionResponse,
    ToolClassificationOverrideRequest,
    ToolClassificationRequeueRequest,
    ToolResponse,
    UpdateScheduleRequest,
    UserPreferencesResponse,
    UserPreferencesUpdateRequest,
    WaitingConversationPage,
    WebSocketExecutorMonitorUpdate,
    WorkflowResponse,
)
from cognis.api.routes.profiling import ProfilingResponse, StartProfilingRequest
from cognis.api.routes.push import PushSubscriptionStatusResponse
from cognis.api.serializers import llm_provider_to_response, step_run_to_response
from cognis.channels.app_contact import AppContactAttachment, AppContactView
from cognis.core.library import (
    LibraryFilters,
    LibraryGroup,
    LibraryGroupsPage,
    LibraryItem,
    LibraryPage,
)
from cognis.core.speech_models import AudioJobView, SpeechCapabilities, SpeechPart, SpeechResponse
from cognis.core.untrusted_content import frame_untrusted
from cognis.core.usage.query_models import (
    UsageAttemptDetail,
    UsagePerformance,
    UsagePrivateAttemptDetail,
    UsageQueryResponse,
    UsageRequestParameters,
)
from cognis.models.config import ModelInfo
from cognis.models.deliverable import TaskDeliverableFreshness, TaskOutputPresentation
from cognis.models.feedback import PublicContentResponse
from cognis.models.rich_data import DeliverableDataResponse
from cognis.models.search import (
    ConversationFlatSearchMatch,
    ConversationFlatSearchResponse,
    ConversationSearchMatch,
    ConversationSearchResponse,
    SearchMatch,
    SearchSessionMatch,
)
from cognis.models.task import TaskDelivery
from cognis.models.usage import UsageServiceTierApplicability, UsageUntieredTariffDeclaration
from cognis.store.direct_turns import DirectTurnStatus


def test_rich_details_read_contracts() -> None:
    from fastapi import FastAPI

    from cognis.api.routes import deliverables, feedback
    from cognis.models.rich_details import RichDetailsResponse

    app = FastAPI()
    app.include_router(deliverables.router)
    app.include_router(feedback.public_router)
    paths = app.openapi()["paths"]
    for path in (
        "/api/v1/deliverables/{deliverable_id}/details",
        "/api/v1/deliverables/share/{token}/details",
        "/api/v1/public/feedback/details",
    ):
        assert paths[path]["get"]["responses"]["200"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/RichDetailsResponse"
        }
    value = RichDetailsResponse.model_validate(
        {
            "data": [{"name": "state", "format": "application/json"}],
            "media": [],
            "size_bytes": 46000,
            "can_view_source": False,
        }
    )
    assert value.data[0].artifact_id is None
    assert value.source is None


def test_document_chat_contracts_match_ui_types() -> None:
    from fastapi import FastAPI

    from cognis.api.routes import deliverables, feedback
    from cognis.models.document_chat import (
        DocumentChatItem,
        DocumentChatMessageRequest,
        DocumentChatState,
    )

    app = FastAPI()
    app.include_router(deliverables.router)
    app.include_router(feedback.public_router)
    paths = app.openapi()["paths"]
    state_ref = {"$ref": "#/components/schemas/DocumentChatState"}
    for path, method in (
        ("/api/v1/deliverables/{deliverable_id}/chat", "get"),
        ("/api/v1/deliverables/{deliverable_id}/chat/messages", "post"),
        ("/api/v1/public/feedback/chat", "get"),
        ("/api/v1/public/feedback/chat/messages", "post"),
    ):
        schema = paths[path][method]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema == state_ref
    source = Path("ui/src/lib/components/rich/document-chat.ts").read_text()

    def ui_fields(name: str) -> set[str]:
        body = re.search(rf"export interface {name} \{{(.*?)\n\}}", source, re.S)
        assert body is not None, name
        return set(re.findall(r"^\s+(\w+)\??:", body.group(1), re.M))

    assert ui_fields("DocumentChatState") == set(DocumentChatState.model_fields)
    assert ui_fields("DocumentChatItem") == set(DocumentChatItem.model_fields)
    assert ui_fields("DocumentChatMessage") == set(DocumentChatMessageRequest.model_fields)


def test_action_run_ui_type_reads_only_response_fields() -> None:
    from pydantic import ValidationError

    from cognis.models.rich_actions import ActionRunResponse

    source = Path("ui/src/lib/components/rich/actions.ts").read_text()
    body = re.search(r"export interface ActionRun \{(.*?)\n\}", source, re.S)
    assert body is not None
    declared = re.sub(r"\{[^{}]*\}", "", re.sub(r"/\*.*?\*/", "", body.group(1), flags=re.S))
    fields = set(re.findall(r"(\w+)\??:", declared))
    assert "error_source" in fields
    assert fields <= set(ActionRunResponse.model_fields)
    run = {
        "run_id": "run_1",
        "lineage_id": "dlv_1",
        "deliverable_id": "dlv_1",
        "action": "add",
        "triggered_by": "user:reader@example.com",
        "surface": "link",
        "status": "failed",
        "error": "Osoba už má vlastního otce.",
        "created_at": datetime(2026, 12, 3, tzinfo=UTC),
    }
    assert ActionRunResponse.model_validate(run).error_source is None
    assert ActionRunResponse.model_validate({**run, "error_source": "document"}).error_source == (
        "document"
    )
    with pytest.raises(ValidationError):
        ActionRunResponse.model_validate({**run, "error_source": "engine"})
    assert "joined" in fields
    assert ActionRunResponse.model_validate({**run, "joined": "unchanged"}).joined == "unchanged"


def test_context_window_preview_contract_matches_producer_and_ui() -> None:
    from cognis.core.context_window_preview import context_window_options
    from cognis.models.agent import MIN_CONTEXT_WINDOW_LIMIT, AgentLLMConfig, AgentRuntimeProfile

    info = ModelInfo(
        model_id="claude-opus-5-5",
        context_window=1_000_000,
        max_input_tokens=872_000,
        max_output_tokens=128_000,
    )
    options = context_window_options(info, model_id=info.model_id, agent_max_tokens=None)
    response = ContextWindowPreviewResponse.model_validate(
        {
            "provider_id": "anthropic",
            "model": info.model_id,
            "catalog_context_window": 1_000_000,
            "catalog_max_input_tokens": 872_000,
            "minimum_context_window_limit": MIN_CONTEXT_WINDOW_LIMIT,
            "slider_min_tokens": 64_000,
            "slider_step_tokens": 8_000,
            "anchors": [128_000, 200_000, 300_000, 400_000, 500_000, 600_000, 800_000],
            "no_effect_from_limit": 904_768,
            "options": [option.as_dict() for option in options],
        }
    )
    dumped = response.model_dump(mode="json")
    assert dumped["no_effect_from_limit"] == 904_768
    assert dumped["anchors"][-1] == 800_000
    assert (
        ContextWindowPreviewResponse.model_validate(
            {**dumped, "no_effect_from_limit": None}
        ).no_effect_from_limit
        is None
    )
    assert set(dumped["options"][0]) == {
        "context_window_limit",
        "effective_context_window",
        "available_prompt_tokens",
        "trigger_tokens",
        "cross_turn_target_tokens",
        "within_turn_target_tokens",
    }
    assert dumped["options"][-1]["context_window_limit"] is None
    with pytest.raises(ValidationError):
        ContextWindowPreviewRequest.model_validate({"include_limits": list(range(9))})
    with pytest.raises(ValidationError):
        AgentLLMConfig.model_validate({"context_window_limit": 1_000})
    with pytest.raises(ValidationError):
        AgentRuntimeProfile.model_validate({"context_window_limit": 1_000})
    assert (
        AgentRuntimeProfile.model_validate({"context_window_limit": 272_000}).model_dump()[
            "context_window_limit"
        ]
        == 272_000
    )


def test_rich_data_response_contract() -> None:
    response = DeliverableDataResponse(
        deliverable_id="dlv_" + "a" * 32,
        source_vector={},
        params={"rated": True},
        default_params={"rated": False},
        blocks={"$.blocks[0]": {"status": "empty", "fields": {"rows": []}}},
        evaluated_at="2026-11-14T00:00:00+00:00",
        evaluator_version="1",
    )
    assert response.model_dump()["default_params"] == {"rated": False}
    assert response.model_dump()["blocks"]["$.blocks[0]"] == {
        "status": "empty",
        "fields": {"rows": []},
        "error": None,
        "source_time": None,
    }


@pytest.mark.parametrize(
    "operation", ["content", "patch", "edits", "publish", "discard", "rebase_to"]
)
def test_draft_operations_use_existing_artifact_id_contract(operation):
    from cognis.core.tool_arguments import validate_tool_arguments
    from cognis.tools.builtin.artifact_tools import ARTIFACT_WRITE_TOOL

    args = {"supersedes": "drf_" + uuid4().hex, "expected_version": 3}
    values = {
        "content": "{}",
        "patch": [{"op": "replace", "path": "/title", "value": "Revised"}],
        "edits": [{"old_string": "before", "new_string": "after"}],
        "publish": True,
        "discard": True,
        "rebase_to": "art_" + uuid4().hex,
    }
    args[operation] = values[operation]
    assert (
        validate_tool_arguments("artifact_write", args, schema=ARTIFACT_WRITE_TOOL.parameters)
        is None
    )


def test_goal_notice_timeline_contract() -> None:
    goal = {
        "condition": "all tests pass",
        "status": "paused",
        "turn": 3,
        "max_turns": 5,
        "decision": "failed",
        "feedback": "Needs a repository token from the user.",
    }
    item = MessageTimelineItem(
        id="system:goal:paused:t",
        sort_key="0001",
        source_refs=[],
        role="system",
        content="Goal paused",
        message_id="goal:paused:t",
        goal=goal,
    )
    restored = MessageTimelineItem.model_validate_json(item.model_dump_json())
    assert restored.model_dump(mode="json")["goal"] == goal


def test_task_outcome_timeline_contracts() -> None:
    reference = {
        "task_id": "contract-task",
        "title": "Morning brief",
        "status": "completed",
        "attempt_number": 2,
    }
    base = {"id": "result", "sort_key": "0001", "source_refs": []}
    for item in (
        MessageTimelineItem(
            **base, role="assistant", content="Brief", message_id="brief", task_outcome=reference
        ),
        AssistantDeliverableTimelineItem(
            **base, deliverable_id="brief-document", format="rich", task_outcome=reference
        ),
    ):
        assert item.model_dump(mode="json")["task_outcome"] == reference
        assert (
            type(item).model_validate_json(item.model_dump_json()).task_outcome.attempt_number == 2
        )
    card = TaskTimelineItem(
        **base,
        task_id="contract-task",
        title="Morning brief",
        status="failed",
        attempt_number=2,
        workflow_step="collect",
        failure_reason="Source unavailable",
        deliverable_ids=["brief-document"],
    )
    assert (
        TaskTimelineItem.model_validate_json(card.model_dump_json()).failure_reason
        == "Source unavailable"
    )


def test_document_comment_count_batch_contract_is_bounded() -> None:
    """A listing can request no rows or up to 100 short exact references."""
    from cognis.api.routes.library import CommentCountsRequest

    assert CommentCountsRequest(refs=[]).refs == []
    with pytest.raises(ValidationError):
        CommentCountsRequest(refs=["x" * 129])
    with pytest.raises(ValidationError):
        CommentCountsRequest(refs=["art_" + "a" * 32] * 101)


def test_task_output_freshness_contract() -> None:
    """Workflow freshness stays distinct from document publication and lineage."""
    freshness = TaskDeliverableFreshness(
        state="stale",
        replacement_status="paused",
        label="Stale — revision 3, revision paused",
    )
    presentation = TaskOutputPresentation(
        deliverable_id="dlv-task-output",
        step_run_id="run-task-output",
        freshness=freshness,
        format="markdown",
        title="Task output",
    )
    assert presentation.model_dump(mode="json")["freshness"] == {
        "state": "stale",
        "replacement_status": "paused",
        "label": "Stale — revision 3, revision paused",
    }
    with pytest.raises(ValidationError):
        TaskDeliverableFreshness(state="approved")


def test_usage_api_client_log_contracts() -> None:
    """The HTTP/tool contracts expose logical paging without changing its default."""
    from pydantic import ValidationError

    from cognis.core.usage.query_models import (
        UsagePrivateRequestLog,
        UsageQuery,
        UsageRequestDetail,
        UsageRequestDetailQuery,
        UsageRequestLog,
        UsageRequestQuery,
    )

    window = {"start": "2026-11-04T00:00:00Z", "end": "2026-11-05T00:00:00Z"}
    assert UsageRequestQuery(**window).pagination_unit == "attempt"
    tree = {"id": "conv_usage_contract", "inclusion": "inclusive"}
    tree_query = UsageQuery(**window, filters={"conversation_tree": tree})
    assert tree_query.filters.conversation_tree.id == "conv_usage_contract"
    assert "session_label" in UsageRequestLog.model_json_schema()["properties"]
    query = UsageRequestQuery(
        **window,
        pagination_unit="request",
        filters={
            "traffic_origins": ["api"],
            "auth_types": ["api_key"],
            "http_status_codes": [200],
        },
    )
    assert query.filters.http_status_codes == [200]
    for dimension in ("traffic_origin", "auth_type", "client", "key"):
        assert UsageQuery(**window, group_by=dimension).group_by == dimension
    with pytest.raises(ValidationError):
        UsageRequestDetailQuery(**window)
    reduced = UsageRequestLog.model_json_schema()["properties"]
    private = UsagePrivateRequestLog.model_json_schema()["properties"]
    assert {"client_id", "key_id", "user_agent", "client_labels"}.isdisjoint(reduced)
    assert {"client_id", "key_id", "user_agent", "client_labels"} <= private.keys()
    assert {"request", "attempts", "next_cursor", "meta"} <= (
        UsageRequestDetail.model_json_schema()["properties"].keys()
    )


@pytest.mark.parametrize(
    "timestamp",
    [
        None,
        datetime(2026, 1, 2, 12),
        datetime(2026, 1, 2, 12, tzinfo=UTC),
        datetime(2026, 1, 2, 14, tzinfo=timezone(timedelta(hours=2))),
    ],
)
def test_conversation_metadata_timestamps_have_explicit_utc_offsets(
    timestamp: datetime | None,
) -> None:
    fields = (
        "created_at",
        "updated_at",
        "last_message_at",
        "last_read_at",
        "starred_at",
        "active_session_updated_at",
        "active_executor_assigned_at",
        "active_executor_expires_at",
    )
    response = ConversationResponse.model_validate(
        {
            "conversation_id": "conv_shared",
            "user_email": "owner@example.com",
            "agent_id": "butler",
            "context": {"type": "web"},
            "status": "active",
            **dict.fromkeys(fields, timestamp),
        }
    )
    expected = "2026-01-02T12:00:00Z" if timestamp is not None else None
    payload = response.model_dump(mode="json")
    assert {field: payload[field] for field in fields} == dict.fromkeys(fields, expected)
    summary = conversation_summary_from_row(
        types.SimpleNamespace(
            conversation_id=response.conversation_id,
            agent_id=response.agent_id,
            created_at=timestamp,
            last_message_at=timestamp,
            last_read_at=timestamp,
        )
    )
    for value in (summary.last_message_at, summary.last_read_at):
        if timestamp is None:
            assert value is None
        else:
            assert value is not None
            parsed = datetime.fromisoformat(value)
            assert parsed.utcoffset() == timedelta(0)
            assert parsed == datetime(2026, 1, 2, 12, tzinfo=UTC)


@pytest.mark.parametrize("family", ["classic", "paper", "porcelain", "gruvbox"])
def test_public_feedback_content_exposes_only_public_theme_family(family: str) -> None:
    response = PublicContentResponse.model_validate(
        {"format": "markdown", "mime_type": "text/markdown", "theme_family": family}
    )
    assert response.theme_family == family
    assert "display" not in PublicContentResponse.model_fields
    assert "theme" not in PublicContentResponse.model_fields
    assert (
        PublicContentResponse(format="markdown", mime_type="text/markdown").theme_family
        == "classic"
    )


@pytest.mark.parametrize("analytics", [True, False])
@pytest.mark.parametrize("guardrails", [True, False])
def test_intaris_detail_preserves_independent_flags(analytics, guardrails) -> None:
    payload = {
        "session_id": "session-flags",
        "intaris_session_id": "session-flags",
        "status": "active",
        "total_calls": 0,
        "approved_count": 0,
        "denied_count": 0,
        "escalated_count": 0,
    }
    legacy = IntarisSessionDetailResponse.model_validate(payload)
    assert legacy.analytics_enabled is True
    assert legacy.guardrails_enabled is True
    result = IntarisSessionDetailResponse.model_validate(
        {
            **payload,
            "analytics_enabled": analytics,
            "guardrails_enabled": guardrails,
        }
    ).model_dump()
    assert result["analytics_enabled"] is analytics
    assert result["guardrails_enabled"] is guardrails


def test_usage_response_exports_performance_and_separate_project_detail() -> None:
    schema = UsageQueryResponse.model_json_schema(mode="serialization")
    metrics = schema["$defs"]["UsageMetrics"]["properties"]
    assert "performance" in metrics
    assert "observed_attempts" in metrics
    assert "registered_attempts" not in metrics
    assert "logical_performance" in metrics
    assert "token_known_attempts" in metrics
    performance = UsagePerformance.model_json_schema(mode="serialization")["properties"]
    assert "generation_tokens_per_second" in performance
    assert "end_to_end_tokens_per_second" in performance
    assert "attempt_failure_rate" in performance
    assert "logical_failure_rate" in performance
    project = UsageAttemptDetail.model_json_schema(mode="serialization")["properties"]
    private = UsagePrivateAttemptDetail.model_json_schema(mode="serialization")["properties"]
    assert "error_summary" in project
    assert "parameters" in project
    assert "logical_timing" in project
    assert "started_at" in project
    assert "prepared_at" not in project
    assert "provider_request_id" not in project
    assert "key_id" not in project
    assert "key_id" in private
    meta = schema["$defs"]["UsageMeta"]["properties"]
    assert {"capture", "projection", "availability"}.issubset(meta)


def test_usage_resource_ranking_contract() -> None:
    from cognis.core.usage.query_models import UsageQuery

    schema = UsageQueryResponse.model_json_schema(mode="serialization")
    assert "ranking_measure" in schema["properties"]
    assert {"key", "label", "metrics"} <= set(schema["$defs"]["UsageGroup"]["properties"])
    for dimension in ["task", "schedule", "conversation"]:
        query = UsageQuery(
            start="2026-01-01T00:00:00Z",
            end="2026-01-02T00:00:00Z",
            view="ranking",
            group_by=dimension,
            filters={"task_origin": "scheduled", "schedule_ids": ["schedule_usage"]},
        )
        assert query.group_by == dimension
        assert query.filters.task_origin == "scheduled"


def test_elevenlabs_credit_quota_uses_the_shared_provider_contract() -> None:
    from cognis.api.models import ProviderUsageResponse
    from cognis.providers.llm.elevenlabs_usage import normalize_subscription_usage

    normalized = normalize_subscription_usage({"character_count": 1536, "character_limit": 10000})
    public = ProviderUsageResponse.model_validate({**normalized, "provider_id": "elevenlabs"})
    serialized = public.model_dump(mode="json")
    assert serialized["source"] == "elevenlabs_subscription_usage"
    credits = serialized["additional_rate_limits"][0]
    assert credits["limit_name"] == "Subscription credits"
    assert credits["primary"]["limit"] == 10000
    assert credits["primary"]["remaining"] == 8464
    assert credits["primary"]["window_duration_mins"] is None


def test_usage_cost_marginals_and_direct_execution_are_additive_contracts() -> None:
    from cognis.core.usage.query_models import UsageSummaryRequest, UsageSummaryResponse

    schema = UsageQueryResponse.model_json_schema(mode="serialization")
    assert "cost_breakdowns" in schema["properties"]
    definitions = schema["$defs"]
    assert definitions["UsageCostBreakdowns"]["properties"]["measure"]["const"] == (
        "known_priced_subtotal"
    )
    assert definitions["UsageCostBreakdown"]["properties"]["dimension"]["enum"] == [
        "subject",
        "agent",
        "provider",
        "model",
    ]
    assert {"partially_priced_attempts", "unallocatable_cost_attempts"} <= (
        definitions["UsageMetrics"]["properties"].keys()
    )
    assert "partially_priced_attempts" in definitions["CostSubtotal"]["properties"]
    request = UsageSummaryRequest.model_json_schema(mode="validation")
    assert request["properties"]["inclusion"]["enum"] == ["self", "direct", "inclusive"]
    assert "execution" in request["$defs"]["UsageSummarySelector"]["properties"]["kind"]["enum"]
    response = UsageSummaryResponse.model_json_schema(mode="serialization")
    assert "physical_sessions" in response["$defs"]["UsageSummaryItem"]["properties"]


@pytest.mark.parametrize("status", list(DirectTurnStatus))
def test_message_admission_accepts_every_durable_processing_status(
    status: DirectTurnStatus,
) -> None:
    response = MessageAdmissionV2Response.model_validate(
        {
            "conversation_id": "admission-conversation",
            "client_txn_id": "admission-transaction",
            "client_message_id": "admission-message",
            "turn_id": "admission-turn",
            "status": status.value,
            "started": False,
            "admission_order": 1,
        }
    )
    assert response.status == status.value
    assert response.before_client_message_id is None
    assert response.input_persisted is False
    assert (
        response.model_copy(update={"input_persisted": True}).model_dump()["input_persisted"]
        is True
    )


def test_work_outputs_expose_revision_and_timestamp_metadata() -> None:
    artifact = WorkArtifact(
        artifact_id="art_report",
        filename="report.csv",
        lineage_id="art_first",
        revision=4,
        latest_revision=4,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    deliverable = WorkDeliverable(
        deliverable_id="dlv_report",
        format="markdown",
        lineage_id="dlv_first",
        revision=4,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    assert artifact.model_dump()["latest_revision"] == 4
    for output in (artifact, deliverable):
        serialized = output.model_dump()
        assert serialized["revision"] == 4
        assert serialized["created_at"] == "2026-01-01T00:00:00Z"
        assert serialized["updated_at"] == serialized["created_at"]


@pytest.mark.parametrize(
    "model",
    [
        TaskCreateRequest,
        TaskUpdateRequest,
        TaskResponse,
        CreateScheduleRequest,
        UpdateScheduleRequest,
        ScheduleResponse,
    ],
)
def test_task_outcome_finish_instructions_are_exposed_in_crud(model):
    assert "on_finish_instructions" in model.model_fields


def test_task_tools_expose_delivery_and_finish_instruction_updates():
    from cognis.tools.builtin.orchestration import CREATE_TASK_TOOL, UPDATE_TASK_TOOL

    for tool in (CREATE_TASK_TOOL, UPDATE_TASK_TOOL):
        properties = tool.parameters["properties"]
        assert "in_app_notifications" in properties["delivery_mode"]["enum"]
        assert "on_finish_instructions" in properties
        assert "direct" in properties["completion_mode_family"]["enum"]


def test_identity_payloads_mark_disabled_users() -> None:
    from types import SimpleNamespace

    from cognis.api.models import UserDataDeleteResponse
    from cognis.api.serializers import (
        project_grant_to_response,
        project_to_response,
        task_comment_to_response,
    )
    from cognis.models.feedback import Attribution

    now = datetime.now(UTC)
    grant = SimpleNamespace(
        grant_id="pg-1",
        project_id="proj-1",
        grantee_type="user",
        grantee_user_email="gone@example.com",
        grantee_group_id=None,
        permission="member",
        granted_by="owner@example.com",
        granted_at=now,
        revoked_at=None,
        note=None,
    )
    disabled = {"gone@example.com"}
    assert project_grant_to_response(grant, disabled=disabled).grantee_disabled is True
    assert project_grant_to_response(grant).grantee_disabled is False
    project = SimpleNamespace(
        project_id="proj-1",
        owner_email="gone@example.com",
        name="Home",
        description=None,
        instructions=None,
        default_workflow_id=None,
        status="active",
    )
    response = project_to_response(project, grants=[grant], disabled=disabled)
    assert response.owner_disabled is True and response.grants[0].grantee_disabled is True
    comment = SimpleNamespace(
        comment_id="c-1",
        task_id="t-1",
        author_email="gone@example.com",
        body="note",
        intent="record_only",
        noop=True,
        target_step=None,
        confidence=None,
        applied=False,
        attempt_number=1,
    )
    assert task_comment_to_response(comment, disabled=disabled).author_disabled is True
    # Submission manifests hash Attribution bytes; the display flag must not change them.
    author = Attribution(kind="verified_user", label="Gone")
    assert "disabled" not in author.model_dump(mode="json")
    assert Attribution(kind="verified_user", label="Gone", disabled=True).model_dump(mode="json")[
        "disabled"
    ]
    assert UserDataDeleteResponse(email="gone@example.com", deleted={"agents": 1}).deleted == {
        "agents": 1
    }


def test_video_diagnostic_contracts_are_default_off_and_bounded() -> None:
    from cognis.models.video import VideoJobView, VideoRequest
    from cognis.providers.video import native_video_capabilities
    from cognis.tools.builtin.video import video_tools

    assert VideoRequest(prompt="Synthetic request").inspect_provider_error is False
    assert native_video_capabilities("omni").provider_error_messages is True
    assert native_video_capabilities("veo").provider_error_messages is False
    field = VideoJobView.model_json_schema()["properties"]["provider_error_message"]
    assert field["default"] is None
    assert {"type": "string", "maxLength": 512} in field["anyOf"]
    tools = {tool.name: tool.parameters for tool in video_tools()}
    get = tools["video_job_get"]["properties"]["inspect_provider_error"]
    assert get["default"] is False and get["type"] == "boolean"
    request = tools["video_generate"]["$defs"]["VideoRequest"]
    assert request["properties"]["inspect_provider_error"]["default"] is False
    assert "inspect_provider_error" not in tools["video_job_list"]["properties"]


@pytest.mark.asyncio
async def test_video_detail_route_requires_explicit_inspection_and_origin(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import FastAPI

    from cognis.api.routes import videos

    app = FastAPI()
    app.include_router(videos.router)
    get = AsyncMock(return_value={"provider_error_message": None})
    app.state.video_service = SimpleNamespace(get=get)
    monkeypatch.setattr(videos, "actor", lambda request: "owner@test")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api.test"
    ) as client:
        response = await client.get("/api/v1/videos/jobs/vjob_contract")
        assert response.status_code == 200
        get.assert_awaited_with(
            "owner@test",
            "vjob_contract",
            wait_seconds=0,
            conversation_id=None,
            inspect_provider_error=False,
        )
        response = await client.get(
            "/api/v1/videos/jobs/vjob_contract",
            params={"conversation_id": "private-origin", "inspect_provider_error": "true"},
        )
        assert response.status_code == 200
        get.assert_awaited_with(
            "owner@test",
            "vjob_contract",
            wait_seconds=0,
            conversation_id="private-origin",
            inspect_provider_error=True,
        )
        get.side_effect = PermissionError("Private origin required")
        response = await client.get(
            "/api/v1/videos/jobs/vjob_contract", params={"inspect_provider_error": "true"}
        )
        assert response.status_code == 404
        assert response.json() == {"detail": "Video resource not found"}


def test_runtime_primary_admission_identity_is_optional_and_round_trips() -> None:
    fields = {
        "turn_id": "turn-admission-contract",
        "session_id": "session-admission-contract",
        "status": "running",
    }
    assert RuntimeActiveTurn.model_validate(fields).primary_client_message_id is None
    fields["primary_client_message_id"] = "client-admission-contract"
    assert (
        RuntimeActiveTurn.model_validate(fields).model_dump()["primary_client_message_id"]
        == fields["primary_client_message_id"]
    )


def test_speech_capabilities_explicitly_describe_native_streaming() -> None:
    """Clients select live capture only when the authorized binding advertises it."""
    batch = SpeechCapabilities(tts=True, stt=True).model_dump(mode="json")
    assert batch["streaming_tts"] is False
    assert batch["streaming_stt"] is False
    live = SpeechCapabilities(
        tts=True,
        stt=True,
        streaming_tts=True,
        streaming_stt=True,
        stt_sample_rate=16_000,
    ).model_dump(mode="json")
    assert live["streaming_tts"] is True
    assert live["streaming_stt"] is True
    assert live["stt_sample_rate"] == 16_000


def test_attachment_upload_limits_route_publishes_both_required_limits() -> None:
    """The composer rejects files and over-cap batches from this response alone."""
    from cognis.api.models import AttachmentUploadLimits
    from cognis.api.routes.artifacts import router

    route = next(
        route
        for route in router.routes
        if getattr(route, "path", "") == "/api/v1/artifacts/upload/limits"
    )
    assert getattr(route, "response_model", None) is AttachmentUploadLimits
    schema = AttachmentUploadLimits.model_json_schema()
    assert sorted(schema["required"]) == ["max_attachments_per_message", "max_upload_bytes"]
    assert {name: field["type"] for name, field in schema["properties"].items()} == {
        "max_upload_bytes": "integer",
        "max_attachments_per_message": "integer",
    }


def test_speech_response_keeps_legacy_url_and_ordered_parts_contract() -> None:
    """HTTP and tools share multipart audio, with the first URL retained for clients."""
    parts = [
        SpeechPart(
            artifact_id="art_" + "a" * 32, audio_url="/audio/first.mp3", content_type="audio/mpeg"
        ),
        SpeechPart(
            artifact_id="art_" + "b" * 32, audio_url="/audio/second.mp3", content_type="audio/mpeg"
        ),
    ]
    response = SpeechResponse(
        audio_url=parts[0].audio_url,
        content_type="audio/mpeg",
        cached=False,
        parts=parts,
        voice="alloy",
        model="tts-1",
    )
    wire = response.model_dump(mode="json")
    assert wire["audio_url"] == wire["parts"][0]["audio_url"]
    assert [part["artifact_id"] for part in wire["parts"]] == [part.artifact_id for part in parts]
    assert wire["adapted"] is False


def test_audio_job_view_contract_contains_references_not_source_content() -> None:
    """Job metadata serializes safely for both polling and restored UI state."""
    response = AudioJobView(
        job_id="audio_" + "a" * 32,
        deliverable_id="dlv_" + "a" * 32,
        mode="podcast",
        status="interrupted",
        total_parts=4,
        completed_parts=2,
        parts=[],
        script_artifact_id=None,
        script_url=None,
        error_code="worker_interrupted",
        created_at="2026-01-01T00:00:00+00:00",
    )
    wire = response.model_dump(mode="json")
    assert wire["status"] == "interrupted"
    assert wire["total_parts"] == 4
    assert "content" not in wire
    assert "script" not in wire


def test_handoff_progress_and_recipient_link_contracts() -> None:
    legacy = HandoffTimelineItem(
        id="handoff:session:8",
        sort_key="0001",
        source_refs=[],
        text="Verified brief.",
        source_session_id="session",
        source_seq=7,
    )
    assert legacy.status == "complete"
    assert legacy.recipient_conversation_id is None
    assert legacy.model_copy(update={"status": "running"}).model_dump()["status"] == "running"
    assert (
        HandoffLinkRequest(
            source_session_id="session",
            source_event_seq=8,
            recipient_conversation_id="recipient",
        ).source_event_seq
        == 8
    )
    assert HandoffLinkResponse(ok=True).model_dump() == {"ok": True}


def test_profiling_contract_preserves_per_controller_state_and_report() -> None:
    from uuid import uuid4

    capture_id = str(uuid4())
    request = StartProfilingRequest.model_validate(
        {"capture_id": capture_id, "options": {"level": "full", "duration_seconds": 600}}
    )
    assert str(request.capture_id) == capture_id
    assert request.targets is None
    response = ProfilingResponse.model_validate(
        {
            "meta": {"capture_id": capture_id},
            "desired": "stop",
            "controllers": {"controller:incarnation": {"state": "stopping", "owned_tracing": True}},
            "reports": {},
        }
    )
    assert response.model_dump()["controllers"]["controller:incarnation"]["state"] == "stopping"
    with pytest.raises(ValidationError):
        StartProfilingRequest.model_validate(
            {
                "capture_id": capture_id,
                "options": {"level": "full", "include_locals": True},
            }
        )


@pytest.mark.parametrize("family", ["porcelain", "classic", "gruvbox", "paper"])
@pytest.mark.parametrize("mode", ["light", "dark", "system"])
def test_user_theme_family_contract(family: str, mode: str) -> None:
    payload = UserPreferencesUpdateRequest.model_validate(
        {"display": {"theme_family": family, "theme": mode}}
    )
    response = UserPreferencesResponse.model_validate(payload.model_dump(mode="json"))
    assert response.display.theme_family == family
    assert response.display.theme == mode


def test_user_theme_family_defaults_and_strict_updates() -> None:
    preferences = UserPreferencesResponse.model_validate({"display": {"theme": "dark"}})
    assert preferences.display.theme_family == "classic"
    assert preferences.display.theme == "dark"
    for family in ["future-family", None, 1, {}]:
        with pytest.raises(ValidationError):
            UserPreferencesUpdateRequest.model_validate({"display": {"theme_family": family}})


def test_chat_v2_error_turn_identity_contract() -> None:
    item = ErrorTimelineItem(
        id="error:turn-contract",
        sort_key="0001",
        source_refs=[],
        title="Turn failed",
        turn_id="turn-contract",
    )
    assert item.model_dump()["turn_id"] == "turn-contract"
    assert ErrorTimelineItem.model_validate(item.model_dump()).turn_id == "turn-contract"
    assert (
        ErrorTimelineItem.model_validate(
            {key: value for key, value in item.model_dump().items() if key != "turn_id"}
        ).turn_id
        is None
    )


def test_onboarding_state_response_contract() -> None:
    assert OnboardingStateResponse().model_dump() == {"status": "pending"}
    for status in ("completed", "dismissed"):
        assert OnboardingStateResponse.model_validate({"status": status}).status == status


def test_executor_monitor_update_contract() -> None:
    frame = WebSocketExecutorMonitorUpdate(
        executor_id="host-linux",
        details_revision=None,
        status="active",
        runtime_state="active",
        desired_config_version=2,
        applied_config_version=2,
        last_observed_at=None,
        resource_snapshot=None,
    )
    assert frame.model_dump(mode="json") == {
        "type": "executor_monitor_update",
        "executor_id": "host-linux",
        "details_revision": None,
        "status": "active",
        "runtime_state": "active",
        "desired_config_version": 2,
        "applied_config_version": 2,
        "last_observed_at": None,
        "resource_snapshot": None,
    }


def test_waiting_conversation_page_contract() -> None:
    response = WaitingConversationPage.model_validate(
        {
            "conversations": {"items": [], "cursor": None, "has_more": False},
            "active_conversation_ids": ["conversation-running"],
        }
    )
    assert response.model_dump() == {
        "conversations": {"items": [], "cursor": None, "has_more": False},
        "active_conversation_ids": ["conversation-running"],
        "activity_complete": True,
    }
    assert (
        WaitingConversationPage.model_validate(
            {**response.model_dump(), "activity_complete": False}
        ).activity_complete
        is False
    )
    with pytest.raises(ValidationError):
        WaitingConversationPage.model_validate(
            {
                "conversations": {"items": [], "cursor": None, "has_more": False},
                "active_conversation_ids": [False],
            }
        )


def test_navigation_summary_contract() -> None:
    model = NavigationSummaryResponse.model_validate(
        {
            "chat_groups": [
                {
                    "count": 3,
                    "has_unread": True,
                    "session_observed": False,
                    "pending_notification_types": ["gate"],
                }
            ],
            "dashboard": {"total": 2, "critical": 1, "warning": 1, "info": 0},
            "schedules": 1,
            "tasks": 4,
        }
    )
    assert model.model_dump()["chat_groups"][0]["active_session_status"] is None
    with pytest.raises(ValidationError):
        NavigationSummaryResponse.model_validate(
            {
                **model.model_dump(),
                "tasks": -1,
            }
        )


def test_background_command_detail_contract() -> None:
    response = BackgroundCommandDetailResponse.model_validate(
        {
            "shell_id": "shell-preview",
            "executor_id": "exec-a",
            "command": "npm run dev",
            "status": "completed",
            "exit_code": 0,
            "output_tail": "Ready",
            "user_email": "user@example.com",
            "turn_id": "turn-private",
        }
    )
    assert response.exit_code == 0
    assert response.output_tail == "Ready"
    assert response.session_id is None
    assert "user_email" not in response.model_dump()
    assert "turn_id" not in response.model_dump()


def test_background_work_item_controls_contract() -> None:
    legacy = BackgroundWorkItemResponse.model_validate(
        {
            "kind": "task",
            "work_id": "task-1",
            "controller_conversation_id": "conv-1",
            "title": "Build",
            "agent_id": "agent-1",
            "status": "running",
        }
    )
    assert legacy.actions == []
    assert legacy.subtitle is None and legacy.next_run_at is None and legacy.expires_at is None

    for kind in ("loop", "goal"):
        item = BackgroundWorkItemResponse.model_validate(
            {
                "kind": kind,
                "work_id": f"{kind}-1",
                "actions": ["stop", "run_now"],
                "controller_conversation_id": "conv-1",
                "title": "Check CI",
                "subtitle": "Every 10 minutes",
                "agent_id": "agent-1",
                "status": "waiting",
                "next_run_at": "2026-11-26T08:00:00Z",
                "expires_at": "2026-11-29T08:00:00Z",
            }
        )
        dumped = item.model_dump(mode="json")
        assert dumped["actions"] == ["stop", "run_now"]
        assert dumped["next_run_at"] == "2026-11-26T08:00:00Z"
        assert dumped["subtitle"] == "Every 10 minutes"

    with pytest.raises(ValidationError):
        BackgroundWorkItemResponse.model_validate({**legacy.model_dump(), "actions": ["delete"]})
    with pytest.raises(ValidationError):
        BackgroundWorkItemResponse.model_validate({**legacy.model_dump(), "kind": "cron"})

    result = BackgroundWorkActionResponse(
        kind="background_command", work_id="shell-1", action="stop", status="killed"
    )
    assert result.model_dump() == {
        "kind": "background_command",
        "work_id": "shell-1",
        "action": "stop",
        "status": "killed",
    }


def test_message_provenance_contract_accepts_remote_and_private_authorship() -> None:
    for metadata in (
        {"private_controller_instruction": True},
        {"channel": "web", "sender": "Remote participant", "untrusted": True},
    ):
        message = MessageTimelineItem(
            id="message:provenance",
            message_id="provenance",
            sort_key="0",
            role="user",
            content="Message",
            message_metadata=metadata,
        )
        assert MessageTimelineItem.model_validate(message.model_dump()).message_metadata == metadata


def test_message_text_streaming_is_independent_of_partial_content() -> None:
    message = MessageTimelineItem(
        id="message:turn-a:phase:0",
        message_id="turn-a",
        sort_key="0",
        role="assistant",
        content="Commentary",
        stable=False,
        status="running",
        partial=True,
        text_streaming=False,
    )
    payload = message.model_dump()
    assert payload["text_streaming"] is False
    assert payload["partial"] is True
    assert MessageTimelineItem.model_validate(payload).text_streaming is False
    del payload["text_streaming"]
    assert MessageTimelineItem.model_validate(payload).text_streaming is None


def test_retry_provider_options_response_matches_ui_contract() -> None:
    assert RetryProviderOptionsResponse().model_dump() == {
        "turn_id": None,
        "provider_id": None,
        "model": None,
        "options": [],
    }
    response = RetryProviderOptionsResponse(
        turn_id="turn-1",
        provider_id="anthropic",
        model="claude-sonnet-4",
        options=[{"provider_id": "backup", "display_name": "Backup", "model": "claude-sonnet-4"}],
    )
    assert response.model_dump()["options"][0] == {
        "provider_id": "backup",
        "display_name": "Backup",
        "model": "claude-sonnet-4",
    }


def test_project_task_page_preserves_readable_card_metadata_without_runtime() -> None:
    page = CursorPage[ProjectTaskSummaryResponse].model_validate(
        {
            "items": [
                {
                    "task_id": "task_project_card",
                    "status": "completed",
                    "created_by": "owner@test.cz",
                    "is_readonly_for_caller": True,
                    "visibility": "project",
                    "priority": 3,
                    "source_type": "schedule",
                    "result_summary": "Ready for review",
                }
            ],
            "cursor": None,
            "has_more": False,
        }
    )
    item = page.model_dump(mode="json")["items"][0]
    assert item["result_summary"] == "Ready for review"
    assert item["priority"] == 3
    assert item["is_readonly_for_caller"] is True
    assert "attention_actions" not in item
    assert "progress_summary" not in item


def test_provider_monitor_contract_includes_freshness_policy_and_usage() -> None:
    response = ProviderMonitorResponse(
        provider_id="claude",
        display_name="Claude",
        monitoring={},
        usage={
            "provider_id": "claude",
            "source": "anthropic_subscription_usage",
            "primary": {"used_percent": 85},
        },
        alert_severity="warning",
    )
    payload = response.model_dump(mode="json")
    assert payload["monitoring"] == {
        "enabled": True,
        "interval_minutes": 15,
        "warning_percent": 20,
        "critical_percent": 0,
    }
    assert payload["usage"]["primary"]["used_percent"] == 85
    assert {
        "checked_at",
        "health_checked_at",
        "next_refresh_at",
        "stale",
        "error",
    } <= payload.keys()


def test_recap_artifact_size_contract_matches_numeric_ui_field() -> None:
    artifact = RecapArtifact(id="art-1", title="image.png", mime_type="image/png", size_bytes=73269)
    assert artifact.model_dump()["size_bytes"] == 73269
    with pytest.raises(ValidationError):
        RecapArtifact(id="art-1", title="image.png", mime_type="image/png", size_bytes="73269")


def test_task_requests_normalize_empty_optional_ids() -> None:
    create = TaskCreateRequest(
        agent_id="agent-1",
        title="Task",
        workflow_id="",
        project_id=" ",
        skill_id="",
    )
    update = TaskUpdateRequest(agent_id="", workflow_id="", project_id="", skill_id="")

    assert create.workflow_id is None
    assert create.project_id is None
    assert create.skill_id is None
    assert update.agent_id is None
    assert update.workflow_id is None
    assert update.project_id is None
    assert update.skill_id is None


def test_task_delivery_defaults_to_preferred_channel() -> None:
    assert TaskCreateRequest(agent_id="agent-1", title="Task").delivery_mode == "preferred_channel"
    assert TaskDelivery().mode == "preferred_channel"


class _FakeRow(types.SimpleNamespace):
    """Flexible stand-in for a SQLAlchemy ORM row in serializer tests."""


def _step_run_row(**overrides: object) -> _FakeRow:
    defaults = {
        "step_run_id": "sr-1",
        "task_id": "task-1",
        "step_name": "execute",
        "step_type": "run",
        "status": "completed",
        "attempt": 1,
        "agent_id": "agent-1",
        "workspace_root": None,
        "working_directory": None,
        "conversation_id": None,
        "session_id": None,
        "intaris_session_id": None,
        "output": None,
        "evaluation": None,
        "runtime_info": None,
        "todos": None,
        "started_at": None,
        "completed_at": None,
        "updated_at": None,
    }
    defaults.update(overrides)
    return _FakeRow(**defaults)


class TestStepRunTodosContract:
    """StepRunResponse.todos must always be list[dict]."""

    def test_empty_list_round_trip(self) -> None:
        response = step_run_to_response(_step_run_row(todos=[]))
        assert response.todos == []

    def test_populated_list_round_trip(self) -> None:
        payload = [
            {"content": "Ship release", "status": "in_progress"},
            {"content": "Write changelog", "status": "pending"},
        ]
        response = step_run_to_response(_step_run_row(todos=payload))
        assert response.todos == payload

    def test_none_is_normalized_to_empty_list(self) -> None:
        response = step_run_to_response(_step_run_row(todos=None))
        assert response.todos == []

    def test_unexpected_dict_is_coerced_to_empty_list(self) -> None:
        # Historical shape drift — StepRunResponse must not raise when a
        # legacy row stored a dict under ``todos``.
        response = step_run_to_response(_step_run_row(todos={"stray": "value"}))
        assert response.todos == []

    def test_non_dict_items_are_filtered(self) -> None:
        response = step_run_to_response(_step_run_row(todos=[{"ok": True}, "garbage"]))
        assert response.todos == [{"ok": True}]

    def test_runtime_info_round_trip(self) -> None:
        payload = {"executor_id": "exec-1", "environment": {"home": "/home/alice"}}
        response = step_run_to_response(_step_run_row(runtime_info=payload))
        assert response.runtime_info == payload

    def test_failed_tool_error_is_shown_without_model_framing(self) -> None:
        framed = frame_untrusted("tool_result", "permission denied: /etc/shadow").text
        response = step_run_to_response(_step_run_row(output={"summary": "x", "error": framed}))
        assert response.output == {"summary": "x", "error": "permission denied: /etc/shadow"}

    def test_response_rejects_non_list_when_constructed_directly(self) -> None:
        with pytest.raises(ValidationError):
            StepRunResponse(
                step_run_id="sr",
                task_id="task",
                step_name="s",
                step_type="run",
                status="running",
                agent_id="agent",
                todos={"wrong": "shape"},  # type: ignore[arg-type]
            )


def test_deliverable_response_round_trip() -> None:
    from cognis.api.chat_v2.schemas import AssistantDeliverableTimelineItem
    from cognis.api.models import TaskDetailResponse

    assert "final_deliverable" in TaskDetailResponse.model_fields
    assert "deliverable" in AssistantDeliverableTimelineItem.model_fields
    response = DeliverableResponse(
        deliverable_id="dlv-1",
        step_run_id="sr-1",
        version=2,
        content="# Result",
        format="markdown",
        title="Implementation summary",
        author_email="writer@cognis.test",
        author_agent_id="agent-writer",
        target="channel",
        outputs={"tests": "passed"},
        status="approved",
    )

    assert response.outputs == {"tests": "passed"}
    assert response.status == "approved"
    item = AssistantDeliverableTimelineItem(
        id="assistant-deliverable:dlv-1",
        sort_key="0001",
        deliverable_id="dlv-1",
        format="markdown",
        deliverable=response,
    )
    restored = AssistantDeliverableTimelineItem.model_validate_json(item.model_dump_json())
    assert restored.deliverable == response
    assert restored.deliverable.author_email == "writer@cognis.test"
    assert restored.deliverable.author_agent_id == "agent-writer"


def test_executor_token_response_allows_non_expiring_tokens() -> None:
    response = ExecutorTokenResponse(executor_id="exec-1", token="jwt", expires_in=None)

    assert response.expires_in is None


def test_search_responses_round_trip_current_intaris_shape() -> None:
    match = SearchMatch(
        session_id="intaris-1",
        kind="reasoning",
        ref_id="audit-1",
        snippet="matched <mark>reasoning</mark>",
        score=0.9,
    )
    session_match = SearchSessionMatch(
        session_id="intaris-1",
        match_count=1,
        top_match=match,
    )
    conversation_match = ConversationSearchMatch(
        conversation_id="conv-1",
        agent_id="agent-1",
        status="active",
        session_id="sess-1",
        intaris_session_id="intaris-1",
        match_count=session_match.match_count,
        top_match=session_match.top_match,
        extra_matches=[
            SearchMatch(
                session_id="intaris-1",
                kind="intention",
                ref_id="audit-2",
                snippet="related <mark>intention</mark>",
                score=0.7,
            )
        ],
        kind_rank=0,
    )
    flat_match = ConversationFlatSearchMatch(
        conversation_id="conv-1",
        agent_id="agent-1",
        status="active",
        session_id="sess-1",
        intaris_session_id="intaris-1",
        match=match,
        kind_rank=0,
    )

    assert (
        ConversationSearchResponse(matches=[conversation_match]).matches[0].top_match.ref_id
        == "audit-1"
    )
    assert (
        ConversationSearchResponse(matches=[conversation_match]).matches[0].extra_matches[0].ref_id
        == "audit-2"
    )
    assert ConversationFlatSearchResponse(matches=[flat_match]).matches[0].match.kind == "reasoning"


def test_push_subscription_status_response_round_trip() -> None:
    response = PushSubscriptionStatusResponse(
        configured=True,
        enabled_subscriptions=1,
        last_error="push endpoint rejected request",
    )

    assert response.configured is True
    assert response.enabled_subscriptions == 1
    assert response.last_error == "push endpoint rejected request"


def test_agent_response_round_trips_sharing_fields() -> None:
    response = AgentResponse(
        agent_id="agent-1",
        owner_email="owner@example.com",
        name="Shared Agent",
        status="active",
        is_shared_with_me=True,
        shared_by_email="owner@example.com",
        granted_permission="use",
        executor_scope="owner_executor",
        is_readonly_for_caller=True,
        agent_profiles={
            "fast": {
                "profile_id": "fast",
                "description": "Low latency",
                "provider_id": "openai",
                "model": "gpt-fast",
                "reasoning_effort": "low",
                "system_prompt_extra": "Be concise.",
            }
        },
        default_agent_profile_id="fast",
    )

    assert response.is_shared_with_me is True
    assert response.shared_by_email == "owner@example.com"
    assert response.executor_scope == "owner_executor"
    assert response.agent_profiles["fast"]["model"] == "gpt-fast"
    assert response.default_agent_profile_id == "fast"


@pytest.mark.parametrize("assignment", ["attached", "unattached", "global", "auto_loaded"])
def test_agent_skill_usage_response_accepts_every_report_row(assignment: str) -> None:
    from cognis.store.models import AgentSkillUsageRow
    from cognis.store.skill_usage import skill_usage_payload

    now = datetime(2026, 11, 4, tzinfo=UTC)
    row = AgentSkillUsageRow(
        load_count=3,
        search_load_count=3,
        last_loaded_at=now - timedelta(days=40),
        created_at=now - timedelta(days=60),
    )
    for usage in (row, None):
        payload = skill_usage_payload(
            usage,
            assignment=assignment,
            agent_updated_at=now - timedelta(days=50),
            tracking_started=now - timedelta(days=60),
            now=now,
        )
        response = AgentSkillUsageResponse.model_validate(
            {"skill_id": "skill-1", "name": "Skill", **payload}
        )
        assert response.assignment == assignment


def test_agent_grant_response_round_trip() -> None:
    response = AgentGrantResponse(
        grant_id="grant-1",
        agent_id="agent-1",
        grantee_type="user",
        grantee_user_email="guest@example.com",
        permission="use",
        executor_scope="grantee_executor",
        granted_by="owner@example.com",
    )

    assert response.grantee_user_email == "guest@example.com"
    assert response.executor_scope == "grantee_executor"


class TestPendingPauseShapeContract:
    """PendingPauseResponse must accept first-class question sets only."""

    def test_questions_as_canonical_shape(self) -> None:
        response = PendingPauseResponse(
            pause_id="p-1",
            pause_type="step_input",
            questions=[
                {
                    "id": "q1",
                    "question": "Choose",
                    "options": [{"id": "approve", "label": "Approve"}],
                }
            ],
        )
        assert response.questions is not None
        assert response.questions[0].id == "q1"
        assert response.questions[0].options[0].id == "approve"

    def test_questions_none_is_allowed_for_non_question_pauses(self) -> None:
        response = PendingPauseResponse(pause_id="p-1", pause_type="step_input")
        assert response.questions is None

    def test_singular_question_is_not_canonical(self) -> None:
        with pytest.raises(ValidationError):
            PendingPauseResponse(
                pause_id="p-1",
                pause_type="step_input",
                question="Legacy?",
            )

    def test_step_response_requires_structured_answers(self) -> None:
        request = StepResponseRequest(
            answers=[{"question_id": "q1", "selected_option_ids": ["yes"]}],
            mode="structured",
        )
        assert request.answers[0].question_id == "q1"


class TestSkillResponseContracts:
    def test_skill_version_accepts_asset_manifest_entries(self) -> None:
        response = SkillVersionResponse(
            version_id="sv-1",
            skill_id="skill-1",
            version_number=1,
            content_hash="a" * 64,
            instructions="hello",
            asset_manifest=[
                {
                    "filename": "scripts/tool.py",
                    "asset_id": "sa-1",
                    "artifact_namespace": "skills",
                    "artifact_object_id": "ska-1",
                    "content_hash": "b" * 64,
                    "size_bytes": 10,
                    "content_type": "text/x-python",
                    "url": "https://example.test/tool.py",
                }
            ],
        )
        assert response.asset_manifest is not None
        assert response.asset_manifest[0].artifact_object_id == "ska-1"

    def test_skill_response_round_trips_current_version_shape(self) -> None:
        response = SkillResponse(
            skill_id="skill-1",
            name="Skill One",
            instructions="hello",
            attach_to_all_agents=False,
            current_version=SkillVersionResponse(
                version_id="sv-1",
                skill_id="skill-1",
                version_number=1,
                content_hash="a" * 64,
                instructions="hello",
            ),
        )
        assert response.current_version is not None
        assert response.current_version.version_id == "sv-1"

    def test_skill_version_round_trips_decomposition_fields(self) -> None:
        response = SkillVersionResponse(
            version_id="sv-1",
            skill_id="skill-1",
            version_number=2,
            content_hash="a" * 64,
            instructions="hello",
            steps=[{"name": "plan", "type": "run", "prompt": "Plan it"}],
            decomposition_source_hash="b" * 64,
            decomposition_stale=True,
        )

        assert response.steps is not None
        assert response.steps[0]["name"] == "plan"
        assert response.decomposition_stale is True


class TestTaskResponseRoundTrip:
    """TaskResponse round trip preserves delivery default and status."""

    def test_defaults(self) -> None:
        response = TaskResponse(
            task_id="task-1",
            title="Task",
            status="running",
            created_by="user@example.com",
            agent_id="agent-1",
            source_type="api",
        )
        assert response.description == ""
        assert response.workflow_state is None
        assert response.completion_mode_family == "auto"
        assert response.created_by_agent_id is None

    @pytest.mark.parametrize("mode", ["auto", "default", "direct"])
    def test_saved_completion_policy_round_trip(self, mode: str) -> None:
        response = TaskResponse(
            task_id="task-policy-contract",
            title="Policy contract",
            status="completed",
            created_by="user@example.com",
            agent_id="agent-1",
            source_type="api",
            completion_mode_family=mode,
        )
        assert (
            TaskResponse.model_validate_json(response.model_dump_json()).completion_mode_family
            == mode
        )


class TestTaskCreateRequest:
    """TaskCreateRequest preserves optional creator-agent marker."""

    def test_created_by_agent_id_defaults_to_none(self) -> None:
        create = TaskCreateRequest(agent_id="agent-1", title="Task")
        assert create.created_by_agent_id is None

    def test_session_policy_accepts_string_clauses(self) -> None:
        create = TaskCreateRequest(
            agent_id="agent-1",
            title="Task",
            session_policy={
                "allow_policies": ["Session may pass AWS SSO"],
                "deny_policies": ["Session must not write through SSM"],
            },
        )

        assert create.session_policy.allow_policies == ["Session may pass AWS SSO"]
        assert create.session_policy.deny_policies == ["Session must not write through SSM"]


class TestScheduleRequests:
    """Schedule requests strip reserved task template fields."""

    def test_create_strips_task_creator_agent_marker(self) -> None:
        request = CreateScheduleRequest(
            name="Daily",
            agent_id="agent-1",
            schedule_type="interval",
            interval_seconds=60,
            task_template={"title": "Task", "created_by_agent_id": "agent-2"},
        )

        assert request.task_template == {"title": "Task"}

    def test_create_accepts_session_policy(self) -> None:
        request = CreateScheduleRequest(
            name="Daily",
            agent_id="agent-1",
            schedule_type="interval",
            interval_seconds=60,
            task_template={"title": "Task"},
            session_policy={"allow_policies": ["Session may pass AWS SSO"]},
        )

        assert request.session_policy.allow_policies == ["Session may pass AWS SSO"]

    def test_create_accepts_agent_profile_id(self) -> None:
        request = CreateScheduleRequest(
            name="Daily",
            agent_id="agent-1",
            agent_profile_id="fast",
            schedule_type="interval",
            interval_seconds=60,
        )

        assert request.agent_profile_id == "fast"

    def test_update_strips_task_creator_agent_marker(self) -> None:
        request = UpdateScheduleRequest(
            task_template={"title": "Task", "created_by_agent_id": "agent-2"}
        )

        assert request.task_template == {"title": "Task"}

    def test_update_accepts_null_agent_profile_id(self) -> None:
        request = UpdateScheduleRequest(agent_profile_id=None)

        assert "agent_profile_id" in request.model_fields_set
        assert request.agent_profile_id is None

    def test_response_includes_agent_profile_id(self) -> None:
        response = ScheduleResponse(
            schedule_id="sched-1",
            name="Daily",
            schedule_type="interval",
            interval_seconds=60,
            agent_id="agent-1",
            agent_profile_id="fast",
            created_by="owner@example.com",
        )

        assert response.agent_profile_id == "fast"


def test_task_rerun_response_round_trip() -> None:
    response = TaskRerunResponse(
        ok=True,
        source_task_id="task-old",
        task_id="task-new",
        status="queued",
        created_new=True,
    )

    assert response.source_task_id == "task-old"
    assert response.task_id == "task-new"
    assert response.created_new is True


def test_task_board_done_group_reports_earlier_run_outcomes() -> None:
    from cognis.api.models import TaskBoardDoneGroupResponse, TaskBoardItemResponse

    latest = TaskBoardItemResponse(
        task_id="task-3",
        title="Homelab watch",
        status="completed",
        agent_id="krtek",
        source_type="schedule",
    )
    group = TaskBoardDoneGroupResponse(
        key="homelab-watch", title="Homelab watch", latest=latest, task_count=3, failed_count=2
    )

    payload = group.model_dump(mode="json")
    assert payload["task_count"] == 3
    assert payload["failed_count"] == 2
    assert payload["cancelled_count"] == 0


def test_task_retry_reuses_action_response_without_new_task_identity() -> None:
    from cognis.api.models import TaskActionResponse

    response = TaskActionResponse(ok=True, task_id="task-recovery", status="running")
    assert TaskActionResponse.model_validate(response.model_dump()) == response
    assert response.model_dump() == {
        "ok": True,
        "task_id": "task-recovery",
        "status": "running",
    }


def test_workflow_response_round_trips_lifecycle_and_lineage() -> None:
    response = WorkflowResponse(
        workflow_id="wf-1",
        name="Workflow",
        lifecycle="ephemeral",
        lineage={"base_workflow_id": "system:software-development"},
    )

    assert response.lifecycle == "ephemeral"
    assert response.lineage == {"base_workflow_id": "system:software-development"}


def test_workflow_response_preserves_step_profile_shape() -> None:
    response = WorkflowResponse(
        workflow_id="wf-1",
        name="Workflow",
        steps=[
            {
                "name": "execute",
                "type": "run",
                "step_profile_id": "system:coding",
                "step_profile_mode": "hard",
                "step_profile": {
                    "matrix": {"filesystem": ["read", "write"]},
                    "tool_overrides": {"include": ["read"], "exclude": ["bash"]},
                    "allow_tool_search": False,
                },
            }
        ],
    )

    assert response.steps[0]["step_profile_id"] == "system:coding"
    assert response.steps[0]["step_profile_mode"] == "hard"
    assert response.steps[0]["step_profile"]["matrix"]["filesystem"] == ["read", "write"]


def test_tool_response_round_trips_classification_fields() -> None:
    response = ToolResponse(
        name="read",
        description="Read a file",
        category="filesystem",
        profile_group="filesystem",
        read_only=True,
        capabilities=["read"],
        classification_status="ready",
        classification_source="declared",
        classification_confidence=1.0,
    )

    assert response.capabilities == ["read"]
    assert response.profile_group == "filesystem"
    assert response.classification_status == "ready"
    assert response.classification_source == "declared"
    assert response.classification_confidence == 1.0


def test_effective_tool_item_round_trips_classification_fields() -> None:
    response = EffectiveToolItemResponse(
        tool_id="builtin:read",
        name="read",
        description="Read a file",
        category="filesystem",
        profile_group="filesystem",
        read_only=True,
        capabilities=["read"],
        classification_status="pending",
        classification_source="llm",
        classification_confidence=0.83,
        permission="allow",
    )

    assert response.capabilities == ["read"]
    assert response.profile_group == "filesystem"
    assert response.classification_status == "pending"
    assert response.classification_source == "llm"
    assert response.classification_confidence == pytest.approx(0.83)


def test_step_profile_response_round_trips_matrix_shape() -> None:
    response = StepProfileResponse(
        profile_id="system:coding",
        name="Coding",
        mode="soft",
        has_override=True,
        is_custom=False,
        config={
            "matrix": {"filesystem": ["read", "write"], "shell": ["write", "privileged"]},
            "allow_tool_search": True,
        },
    )

    assert response.profile_id == "system:coding"
    assert response.has_override is True
    assert response.is_custom is False
    assert response.config["matrix"]["filesystem"] == ["read", "write"]


def test_step_profile_response_represents_stored_system_profiles() -> None:
    from cognis.core.step_profile_management import response as step_profile_response
    from cognis.core.step_profiles import SEED_STEP_PROFILES

    produced = step_profile_response(SEED_STEP_PROFILES["system:default"])
    restored = StepProfileResponse.model_validate(produced.model_dump(mode="json"))

    assert restored.is_system is True
    assert restored.is_custom is False
    assert restored.description
    assert restored.config["all_tools"] is True
    assert "source:local_mcp" in restored.config["deferred"]
    assert "agent_group_exposure" not in restored.config


def test_tool_classification_action_models_round_trip() -> None:
    requeue = ToolClassificationRequeueRequest(
        tool_id="mcp:github:search/issues", pending_only=False
    )
    override = ToolClassificationOverrideRequest(
        tool_id="mcp:github:search/issues",
        profile_group="development",
        capabilities=["read"],
    )
    response = ToolClassificationActionResponse(updated=1, status="queued")

    assert requeue.tool_id == "mcp:github:search/issues"
    assert override.profile_group == "development"
    assert override.capabilities == ["read"]
    assert response.updated == 1
    assert response.status == "queued"


class TestModelRoutingContracts:
    def test_model_routing_defaults_to_empty_route_entries(self) -> None:
        response = ModelRoutingResponse()

        assert response.default == ModelRoutingEntry(model=None, reasoning_effort=None)
        assert response.image_generation == ModelRoutingEntry(model=None, reasoning_effort=None)
        assert response.attachment_analysis == ModelRoutingEntry(model=None, reasoning_effort=None)

    def test_model_routing_preserves_nested_entry_shape(self) -> None:
        response = ModelRoutingResponse(
            default={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
            speech_to_text={"model": "gpt-4o-transcribe", "reasoning_effort": None},
        )

        assert response.default.model == "gpt-5.4"
        assert response.default.reasoning_effort == "xhigh"
        assert response.speech_to_text.model == "gpt-4o-transcribe"


class TestLLMProviderSerializer:
    """Provider list enriches stored models with derived capability fields."""

    def _provider_row(self, **config_overrides: object) -> _FakeRow:
        config = {
            "preset": "openai",
            "default_model": "gpt-5.4",
            "models": [
                {
                    "model_id": "gpt-5.4",
                    "supports_reasoning": True,
                },
                {
                    "model_id": "gpt-4o-mini",
                    "supports_reasoning": False,
                },
            ],
            **config_overrides,
        }
        return _FakeRow(
            provider_id="openai",
            display_name="OpenAI",
            location="controller",
            backend="litellm",
            config=config,
            is_default=True,
            status="active",
            created_at=None,
            updated_at=None,
            last_test=None,
        )

    def test_reasoning_model_gets_reasoning_efforts_populated(self) -> None:
        response = llm_provider_to_response(self._provider_row())

        reasoning_model = next(m for m in response.models if m["model_id"] == "gpt-5.4")
        assert reasoning_model["reasoning_efforts"] == [
            "default",
            "none",
            "low",
            "medium",
            "high",
            "xhigh",
        ]

    def test_non_reasoning_model_keeps_empty_reasoning_efforts(self) -> None:
        response = llm_provider_to_response(self._provider_row())

        standard_model = next(m for m in response.models if m["model_id"] == "gpt-4o-mini")
        assert standard_model.get("reasoning_efforts", []) == []

    def test_explicitly_configured_reasoning_efforts_are_preserved(self) -> None:
        response = llm_provider_to_response(
            self._provider_row(
                models=[
                    {
                        "model_id": "gpt-5.4",
                        "supports_reasoning": True,
                        "reasoning_efforts": ["default", "low", "high"],
                    }
                ]
            )
        )

        reasoning_model = next(m for m in response.models if m["model_id"] == "gpt-5.4")
        assert reasoning_model["reasoning_efforts"] == ["default", "low", "high"]


def test_background_tool_call_response_contract_is_strict() -> None:
    payload = BackgroundToolCallV2Response(
        conversation_id="conv-1",
        call_id="call-1",
        tool_name="bash",
        status="already_requested",
        server_time="2026-10-01T00:00:00Z",
    ).model_dump(mode="json")
    assert set(payload) == {"conversation_id", "call_id", "tool_name", "status", "server_time"}
    with pytest.raises(ValidationError):
        BackgroundToolCallV2Response.model_validate({**payload, "status": "moved"})
    with pytest.raises(ValidationError):
        BackgroundToolCallV2Response.model_validate({**payload, "shell_id": "shell_1"})


def test_upstream_request_error_body_contract() -> None:
    import httpx
    from openai import BadRequestError

    from cognis.api.routes.inference import upstream_failure

    exc = BadRequestError(
        "private upstream text",
        response=httpx.Response(400, request=httpx.Request("POST", "https://provider.test")),
        body={"error": {"code": "json_validate_failed", "message": "private upstream text"}},
    )
    response = upstream_failure(exc)
    assert response.status_code == 422
    assert json.loads(response.body) == {
        "error": {"code": "upstream_json_validate_failed", "category": "request"}
    }


@pytest.mark.parametrize("can_edit", [True, False, None])
def test_queued_edit_capability_survives_chat_projection(can_edit: bool | None) -> None:
    from cognis.api.chat_v2.schemas import QueueState
    from cognis.api.chat_v2.sync import queue_state_from_messages
    from cognis.api.models import QueuedMessagesResponse

    message: dict[str, object] = {"queue_id": "queue-1", "content": "queued", "position": 1}
    if can_edit is not None:
        message["can_edit"] = can_edit
    projected = queue_state_from_messages([message])
    restored = QueueState.model_validate_json(projected.model_dump_json())
    assert restored.messages[0].can_edit is bool(can_edit)
    rest_response = QueuedMessagesResponse(messages=[message], queued_count=1)
    restored_rest = QueuedMessagesResponse.model_validate_json(rest_response.model_dump_json())
    assert restored_rest.messages[0].can_edit is bool(can_edit)


def test_library_contracts() -> None:
    """List contracts retain origin, lineage and nullable detached provenance."""
    row = LibraryItem.model_validate(
        {
            "id": "art_contract_upload",
            "kind": "artifact",
            "title": "brief.pdf",
            "format": "application/pdf",
            "created_at": "2026-10-17T06:00:00Z",
            "updated_at": "2026-10-17T06:00:00Z",
            "status": "attached",
            "origin": "user",
        }
    )
    page = LibraryPage(items=[row]).model_dump(mode="json")
    assert page["items"][0]["origin"] == "user"
    assert page["items"][0]["conversation_id"] is None
    assert page["items"][0]["sharing"] == []
    assert page["items"][0]["agent_avatar_url"] is None
    assert page["items"][0]["project_icon"] is None
    assert "project_visible" not in page["items"][0]
    assert page["next_cursor"] is None
    assert (
        LibraryGroupsPage(groups=[LibraryGroup(id="", label="No project", count=1)]).groups[0].id
        == ""
    )
    folded = LibraryGroup(
        id="schedule:s1", label="Watch", count=4, kind="schedule", runs=3, at="2026-11-20T08:00:00Z"
    ).model_dump(mode="json")
    assert (folded["kind"], folded["runs"], folded["at"]) == (
        "schedule",
        3,
        "2026-11-20T08:00:00Z",
    )
    assert page["items"][0]["run_at"] is None
    assert LibraryFilters.model_validate({"group_id": "schedule:s1"}).group_id == "schedule:s1"
    with pytest.raises(ValidationError):
        LibraryFilters.model_validate({"origin": "upload"})


def test_library_storage_contracts_match_routes_and_ui_types() -> None:
    """Storage routes return the core models; the TypeScript mirror has the same fields."""
    from fastapi import FastAPI

    from cognis.api.routes import library as library_routes
    from cognis.core import storage_stats

    app = FastAPI()
    app.include_router(library_routes.router)
    paths = app.openapi()["paths"]
    for path, model in (
        ("/api/v1/library/storage/summary", "StorageSummary"),
        ("/api/v1/library/storage/breakdown", "StorageBreakdown"),
        ("/api/v1/library/storage/lineages", "StorageLineages"),
        ("/api/v1/library/storage/growth", "StorageGrowth"),
    ):
        schema = paths[path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema == {"$ref": f"#/components/schemas/{model}"}
        params = {param["name"] for param in paths[path]["get"]["parameters"]}
        assert "scope" in params
    source = Path("ui/src/lib/library.ts").read_text()

    def ui_fields(name: str) -> set[str]:
        body = re.search(rf"export interface {name} \{{(.*?)\n\}}", source, re.S)
        assert body is not None, name
        declared = re.sub(r"/\*.*?\*/", "", body.group(1), flags=re.S)
        return set(re.findall(r"^\s+(\w+)\??:", declared, re.M))

    for name in (
        "StorageCategory",
        "StorageInventoryReport",
        "StorageSummary",
        "StorageBreakdownRow",
        "StorageBreakdownOther",
        "StorageBreakdown",
        "StorageLineage",
        "StorageLineages",
        "StorageGrowthDay",
        "StorageSnapshotDay",
        "StorageGrowth",
    ):
        assert ui_fields(name) == set(getattr(storage_stats, name).model_fields), name
    listed = {name for name, field in LibraryItem.model_fields.items() if not field.exclude}
    assert ui_fields("LibraryItem") == listed
    summary = storage_stats.StorageSummary(
        scope="mine",
        computed_at=datetime(2026, 12, 4, tzinfo=UTC),
        objects=0,
        original_bytes=0,
        stored_bytes=0,
        measured_objects=0,
        measured_original_bytes=0,
        categories=[
            storage_stats.StorageCategory(
                category=name,
                objects=0,
                original_bytes=0,
                stored_bytes=0,
                measured_objects=0,
                measured_original_bytes=0,
            )
            for name in ("head", "older", "temporary")
        ],
    ).model_dump(mode="json")
    assert summary["computed_at"] == "2026-12-04T00:00:00Z"
    # Before the first inventory there is no measurement time and no report.
    assert (summary["inventory_at"], summary["inventory"]) == (None, None)
    with pytest.raises(ValidationError):
        storage_stats.StorageCategory(
            category="trash",
            objects=0,
            original_bytes=0,
            stored_bytes=0,
            measured_objects=0,
            measured_original_bytes=0,
        )
    item = LibraryItem.model_validate(
        {
            "id": "art_contract_upload",
            "kind": "artifact",
            "format": "image/png",
            "created_at": "2026-10-17T06:00:00Z",
            "updated_at": "2026-10-17T06:00:00Z",
            "status": "temporary",
            "origin": "user",
        }
    ).model_dump(mode="json")
    assert (item["revision_count"], item["lineage_original_bytes"]) == (None, None)
    from cognis.core.content_labels import EMPTY_LABELS_VERSION

    assert (item["labels"], item["labels_version"], item["last_accessed_at"]) == (
        {},
        EMPTY_LABELS_VERSION,
        None,
    )
    labelled = LibraryItem.model_validate(
        {
            **item,
            "labels": {"app": "journal"},
            "labels_version": "0123456789abcdef",
            "last_accessed_at": "2026-12-04T08:00:00Z",
        }
    ).model_dump(mode="json")
    assert labelled["last_accessed_at"] == "2026-12-04T08:00:00Z"
    breakdown = storage_stats.StorageBreakdown(
        scope="mine",
        computed_at=datetime(2026, 12, 4, tzinfo=UTC),
        dimension="access_age",
        rows=[storage_stats.StorageBreakdownRow(key="never", objects=1, original_bytes=10)],
        access_tracking_started_at=datetime(2026, 12, 1, tzinfo=UTC),
    ).model_dump(mode="json")
    assert breakdown["access_tracking_started_at"] == "2026-12-01T00:00:00Z"


def test_deliverable_icon_contract_is_shared_by_listing_and_metadata() -> None:
    """Library rows, deliverable metadata and revision summaries carry one icon shape."""
    from cognis.api.models import DeliverableRevisionSummary

    assert LibraryPage(items=[]).model_dump(mode="json") == {"items": [], "next_cursor": None}
    image = {"kind": "image", "url": "/api/v1/deliverables/dlv-1/media/media_x?w=160", "alt": "Cup"}
    named = {"kind": "name", "name": "activity", "alt": None}
    row = LibraryItem.model_validate(
        {
            "id": "dlv-1",
            "kind": "deliverable",
            "format": "rich",
            "created_at": "2026-11-26T06:00:00Z",
            "updated_at": "2026-11-26T06:00:00Z",
            "status": "published",
            "origin": "agent",
            "icon": image,
        }
    )
    assert LibraryPage(items=[row]).model_dump(mode="json")["items"][0]["icon"] == {
        **image,
        "name": None,
        "accent": None,
    }
    metadata = DeliverableResponse(
        deliverable_id="dlv-1", version=1, content="", status="published", icon=named
    )
    assert DeliverableResponse.model_validate_json(metadata.model_dump_json()).icon == metadata.icon
    revision = DeliverableRevisionSummary(deliverable_id="dlv-1", revision=1, status="published")
    assert revision.model_dump(mode="json")["icon"] is None
    with pytest.raises(ValidationError):
        LibraryItem.model_validate({**row.model_dump(), "icon": {"kind": "emoji", "name": "x"}})


@pytest.mark.parametrize(
    "kind", ["agent", "project", "conversation", "task", "schedule", "deliverable", "artifact"]
)
def test_palette_navigation_projection_contract(kind: str) -> None:
    """Every search producer shares the compact, nullable navigation contract."""
    from cognis.core.palette import PalettePage

    page = PalettePage.model_validate(
        {
            "items": [
                {
                    "kind": kind,
                    "id": f"{kind}-palette-contract",
                    "title": "Command palette",
                    "project_id": None,
                    "agent_id": None,
                    "status": None,
                    "format": None,
                    "updated_at": "2026-10-23T12:00:00Z",
                    "href": "/",
                }
            ],
        }
    ).model_dump(mode="json")
    assert page["next_cursor"] is None
    assert page["items"][0]["size_bytes"] == 0
    assert set(page["items"][0]) == {
        "kind",
        "id",
        "title",
        "project_id",
        "agent_id",
        "agent_name",
        "agent_avatar_url",
        "project_avatar_url",
        "project_icon",
        "project_color",
        "origin",
        "producer_name",
        "status",
        "format",
        "updated_at",
        "href",
        "size_bytes",
        "icon",
    }
    assert page["items"][0]["icon"] is None
    assert "content" not in page["items"][0]


def test_feedback_only_chat_send_preserves_separate_feedback_contract() -> None:
    from cognis.models.feedback import IncludedFeedback

    included = IncludedFeedback(
        preflight_id=uuid4().hex,
        creation_key=uuid4().hex,
        manifest_hash=sha256(b"feedback-only chat send").hexdigest(),
    )
    request = SendMessageV2Request(client_message_id=uuid4().hex, feedback=included)
    assert request.content == "" and request.attachments == []
    assert request.feedback == included
    with pytest.raises(ValidationError):
        SendMessageV2Request(client_message_id=uuid4().hex)


def test_chat_receipt_accepts_canonical_feedback_receipt() -> None:
    from cognis.models.feedback import SubmissionReceipt

    receipt = SubmissionReceipt(
        submission_id=uuid4().hex,
        creation_key=uuid4().hex,
        manifest_hash=sha256(b"frozen feedback contract").hexdigest(),
        delivery="pending",
        work="queued",
        reconciling=True,
        version=1,
        check_delivery_available=True,
        review_again_available=False,
    )
    response = SendMessageV2Response(
        status="queued",
        client_txn_id=uuid4().hex,
        client_message_id=uuid4().hex,
        conversation_id=uuid4().hex,
        server_time="2026-01-01T00:00:00Z",
        feedback_receipt=receipt,
    )
    assert response.model_dump(mode="json")["feedback_receipt"] == receipt.model_dump(mode="json")


def test_feedback_transcript_openapi_keeps_strict_input_and_output_schemas() -> None:
    from fastapi import FastAPI

    from cognis.api.routes.feedback import public_router, router

    app = FastAPI()
    app.include_router(router)
    app.include_router(public_router)
    schemas = app.openapi()["components"]["schemas"]
    transcripts = [
        schema for schema in schemas.values() if schema.get("title") == "TranscriptSourceRef"
    ]
    assert transcripts
    for schema in transcripts:
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == {
            "kind",
            "conversation_id",
            "source_event",
            "source_item_id",
            "field_path",
        }
        assert schema["properties"]["representation"]["anyOf"] == [
            {"const": "chat-item-as-of-event-v1", "type": "string"},
            {"type": "null"},
        ]
    # The omission serializer must not turn persisted manifests/responses into untyped objects.
    resolved = [
        schema for schema in schemas.values() if schema.get("title") == "ResolvedFeedbackSource"
    ]
    assert resolved
    for schema in resolved:
        source = schema["properties"]["source"]
        assert source["discriminator"]["mapping"]["transcript"].rsplit("/", 1)[-1] in schemas


def test_app_contact_attachment_accepts_legacy_metadata() -> None:
    attachment = AppContactAttachment(
        artifact_id=f"art_{uuid4().hex}", filename="notes.txt", href="/attachment"
    )
    assert attachment.kind == "file"
    assert attachment.mime_type == "application/octet-stream"
    assert attachment.size_bytes == 0


def test_app_contact_message_exposes_sent_deliverables_without_content() -> None:
    from cognis.channels.app_contact import AppContactMessage

    assert set(
        AppContactMessage.model_fields["deliverables"].annotation.__args__[0].model_fields
    ) == {
        "deliverable_id",
        "lineage_id",
        "revision",
        "title",
        "format",
    }


def test_app_contact_contract_has_no_sender_runtime_or_agent_permissions() -> None:
    from cognis.api.app_contact_presentation import contact_agent_response

    identity = contact_agent_response(
        types.SimpleNamespace(
            agent_id="contact-agent",
            owner_email="sender@example.com",
            name="Contact agent",
            display_name="Contact agent",
            avatar_image_id="img_contact",
            avatar_url=None,
            system_prompt="Private sender instructions",
            tools={"private_tool": {}},
        ),
        types.SimpleNamespace(conversation_id="recipient-contact"),
    )
    assert identity.is_contact_only
    assert identity.contact_conversation_id == "recipient-contact"
    assert (
        identity.avatar_url
        == "/api/v1/images/img_contact?size=256&conversation_id=recipient-contact"
    )
    assert identity.system_prompt is identity.tools is identity.permissions is None
    assert not identity.is_shared_with_me
    assert (
        AgentResponse(
            agent_id="owned-agent", owner_email="sender@example.com", name="Owned", status="active"
        ).is_contact_only
        is False
    )
    assert set(AppContactView.model_fields) == {
        "id",
        "agent_name",
        "agent_avatar_url",
        "sender_email",
        "sender_disabled",
        "title",
        "state",
        "expires_at",
        "can_reply",
        "blocked",
        "conversation_id",
        "main_conversation_id",
        "messages",
        "working",
        "queued",
    }
    from cognis.api.routes.app_contacts import AppContactViewResponse

    activity = AppContactViewResponse.model_fields["activity"].annotation.__args__[0]
    # Tool names and timing only: never arguments, output, evaluation or delegated work.
    assert set(activity.model_fields) == {
        "kind",
        "id",
        "sort_key",
        "call_id",
        "tool_name",
        "display_name",
        "parent_call_id",
        "turn_id",
        "assistant_phase_index",
        "turn_cycle_index",
        "status",
        "is_error",
        "duration_ms",
        "created_at",
        "updated_at",
    }


@pytest.mark.parametrize(
    "model", [ConversationCreateRequest, ConversationOpenRequest, ConversationResolveRequest]
)
def test_startup_profile_modes_are_separate_from_profile_identifiers(model: type) -> None:
    assert model(agent_id="engineering").agent_profile_mode is None
    for mode in ["auto", "default"]:
        request = model(agent_id="engineering", agent_profile_mode=mode, agent_profile_id="auto")
        assert request.agent_profile_mode == mode
        assert request.agent_profile_id == "auto"
    with pytest.raises(ValidationError):
        model(agent_id="engineering", agent_profile_mode="adaptive")


def test_document_people_and_public_link_contracts() -> None:
    from cognis.core.document_people import PeoplePage, PersonGrant, PersonGrantRequest
    from cognis.models.feedback import ShareResponse

    request = PersonGrantRequest(principal_email="reader@cognis.test", expected_version=0)
    assert request.allow_comments is request.allow_actions is request.revoked is False
    assert set(PersonGrantRequest.model_fields) == {
        "principal_email",
        "expected_version",
        "allow_comments",
        "allow_actions",
        "revoked",
    }
    with pytest.raises(ValidationError):
        PersonGrantRequest(principal_email="reader@cognis.test", expected_version=0, dispatch=True)
    page = PeoplePage(
        kind="artifact",
        lineage_id="art_" + "1" * 32,
        items=[
            PersonGrant(
                principal_email="reader@cognis.test", allow_comments=False, version=1, revoked=False
            )
        ],
    )
    assert PeoplePage.model_validate(page.model_dump()) == page
    assert {"can_copy", "link_mode", "allow_actions"} <= ShareResponse.model_fields.keys()


def test_untiered_estimate_configuration_and_public_applicability_contract() -> None:
    """Both provider API DTOs preserve the same typed configured declaration."""
    declaration = UsageUntieredTariffDeclaration.model_validate(
        {
            "version": 1,
            "scope": {
                "version": 1,
                "resource": "openai.embeddings.create",
                "abi_revision": 1,
            },
            "billing_basis": "aggregate_input_tokens",
        }
    )
    configured = {
        "models": [
            {
                "model_id": "text-embedding-3-small",
                "input_cost_per_mtok": 2.0,
                "untiered_tariff": declaration.model_dump(mode="json"),
            }
        ]
    }
    for payload in (
        LLMProviderRequest(display_name="Aggregate estimate", config=configured),
        LLMProviderUpdateRequest(config=configured),
    ):
        assert ModelInfo.model_validate(payload.config["models"][0]).untiered_tariff == declaration
    evidence = UsageServiceTierApplicability(
        state="not_applicable",
        scope=declaration.scope,
    )
    public = UsageRequestParameters(service_tier_applicability=evidence)
    assert public.model_dump(mode="json")["service_tier_applicability"] == evidence.model_dump(
        mode="json"
    )
    assert UsageRequestParameters().service_tier_applicability is None


def test_live_data_contract_preserves_transient_image_manifest() -> None:
    """The API carries row-scoped media through the canonical response model."""
    response = DeliverableDataResponse.model_validate(
        {
            "deliverable_id": "dlv_bags",
            "params": {},
            "source_vector": {},
            "evaluated_at": "2026-01-01T00:00:00Z",
            "evaluator_version": "1",
            "blocks": {},
            "media_manifest": {"media_bag": {"artifact_ref": "art_bag", "mime_type": "image/png"}},
        }
    )
    assert response.model_dump()["media_manifest"] == {
        "media_bag": {"artifact_ref": "art_bag", "mime_type": "image/png"}
    }


def test_side_thread_contract_matches_producers_and_ui() -> None:
    from cognis.api.chat_v2.schemas import (
        CommandV2Response,
        SideThread,
        SideThreadCreateRequest,
        SideThreadDeltaMessage,
        SideThreadUpdatedMessage,
    )
    from cognis.api.routes.side_threads import side_thread_payload
    from cognis.core.side_threads import SideThreadView

    now = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    view = SideThreadView(
        thread_id="sess_thread",
        conversation_id="conv_a",
        requester_email="owner@example.test",
        kind="btw",
        status="running",
        anchor=None,
        after_item_id="item_a",
        question="what is a fork?",
        answer_preview=None,
        turn_count=1,
        follow_up_allowed=False,
        created_at=now,
        updated_at=now,
    )
    thread = side_thread_payload(view)
    # The UI's SideThread interface; the requester identity is never exposed.
    assert set(thread) == {
        "thread_id",
        "conversation_id",
        "kind",
        "status",
        "anchor",
        "after_item_id",
        "question",
        "answer_preview",
        "turn_count",
        "follow_up_allowed",
        "created_at",
        "updated_at",
    }
    SideThreadUpdatedMessage.model_validate({"type": "side_thread_updated", "thread": thread})
    # The UI's SideThreadDeltaMessage interface.
    delta = SideThreadDeltaMessage(
        type="side_thread_delta",
        thread_id="sess_thread",
        conversation_id="conv_a",
        turn_id="turn_a",
        cycle=0,
        text="Partial",
        seq=1,
    ).model_dump()
    assert set(delta) == {"type", "thread_id", "conversation_id", "turn_id", "cycle", "text", "seq"}
    started = CommandV2Response.model_validate(
        {
            "conversation_id": "conv_a",
            "client_txn_id": "txn",
            "status": "completed",
            "result_type": "side_thread_started",
            "text": "",
            "data": {"thread": thread},
            "server_time": now.isoformat(),
        }
    )
    assert SideThread.model_validate(started.data["thread"]).kind == "btw"
    with pytest.raises(ValidationError):
        SideThreadCreateRequest.model_validate({"kind": "btw", "anchor": None, "quote": "x"})


def test_trash_service_models_represent_every_entry_and_denial() -> None:
    from cognis.api.common import api_exception
    from cognis.api.models import ErrorResponse
    from cognis.core.content_lifecycle import (
        ContentInUseError,
        ContentUseItem,
        TrashEntry,
        entry_view,
        in_use_message,
    )
    from cognis.store.models import ContentTrashRow

    now = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    for state, actor_kind in (
        ("trashed", "person"),
        ("restored", "agent"),
        ("purged", "rule"),
    ):
        row = ContentTrashRow(
            trash_id="trash_1",
            kind="deliverable",
            lineage_id="dlv_1",
            scope="document",
            owner_email="alice@example.com",
            project_id=None,
            title=None,
            item_count=2,
            original_bytes=10,
            stored_bytes=None,
            actor_kind=actor_kind,
            actor_email="alice@example.com" if actor_kind != "rule" else None,
            actor_agent_id="author" if actor_kind == "agent" else None,
            rule_id="rule_1" if actor_kind == "rule" else None,
            chat_attachments_allowed=actor_kind == "rule",
            state=state,
            trashed_at=now,
            purge_after=now + timedelta(days=7),
            restored_at=now if state == "restored" else None,
            purged_at=now if state == "purged" else None,
            object_keys=["deliverables/dlv_1"],
        )
        view = entry_view(row)
        assert TrashEntry.model_validate(view.model_dump(mode="json")) == view

    uses = [
        ContentUseItem(
            target_id="art_1",
            user_kind="document",
            ref_kind="media",
            blocking=True,
            user_id="dlv_2",
            title="Report",
            owner_email="alice@example.com",
        ),
        ContentUseItem(
            target_id="art_1",
            user_kind="knowledgebase",
            ref_kind="knowledgebase",
            blocking=True,
            owner_email="bob@example.com",
        ),
    ]
    denial = ContentInUseError(in_use_message("art_1", uses), uses)
    body = api_exception(denial.status, denial.code, denial.message, details=denial.details).detail
    error = ErrorResponse.model_validate({"error": body}).error
    assert (error.code, error.details) == ("in_use", denial.details)
    assert [ContentUseItem.model_validate(item) for item in error.details["in_use"]] == uses
    assert error.message == (
        "art_1 is in use and cannot be deleted. Used by: document 'Report' (dlv_2), "
        "1 knowledgebase of bob@example.com. Remove these uses first."
    )


def test_trash_routes_return_the_service_models_and_match_the_ui_types() -> None:
    """Delete and Trash routes return the core models; the TypeScript mirror has their fields."""
    from fastapi import FastAPI

    from cognis.api.common import api_exception
    from cognis.api.models import ErrorResponse
    from cognis.api.routes import library as library_routes
    from cognis.core import content_lifecycle

    app = FastAPI()
    app.include_router(library_routes.router)
    paths = app.openapi()["paths"]
    item = "/api/v1/library/items/{kind}/{ref}"
    for path, method, status, model in (
        (f"{item}/deletion-impact", "get", "200", "DeletionImpact"),
        (f"{item}/trash", "post", "201", "TrashResult"),
        ("/api/v1/library/trash", "get", "200", "TrashPage"),
        ("/api/v1/library/trash/{trash_id}/restore", "post", "200", "RestoreResult"),
        ("/api/v1/library/trash/{trash_id}", "delete", "202", "TrashEntry"),
    ):
        response = paths[path][method]["responses"][status]
        assert response["content"]["application/json"]["schema"] == {
            "$ref": f"#/components/schemas/{model}"
        }, path
    request = app.openapi()["components"]["schemas"]["TrashRequest"]
    assert set(request["properties"]) == {
        "scope",
        "include_exclusive_dependencies",
        "impact_digest",
    }

    source = Path("ui/src/lib/library.ts").read_text()

    def ui_fields(name: str) -> set[str]:
        body = re.search(rf"export interface {name} \{{([^\n]*)\}}$", source, re.M) or re.search(
            rf"export interface {name} \{{(.*?)\n\}}", source, re.S
        )
        assert body is not None, name
        declared = re.sub(r"/\*.*?\*/", "", body.group(1), flags=re.S)
        return set(re.findall(r"(?:^|[{;\n])\s*(\w+)\??:", declared))

    for name in (
        "TrashedItem",
        "ContentUseItem",
        "DeletionImpact",
        "TrashEntry",
        "TrashResult",
        "RestoreResult",
        "TrashPage",
    ):
        assert ui_fields(name) == set(getattr(content_lifecycle, name).model_fields), name
    # ``in_trash`` carries only the deadline and, for restorers, the entry; never the owner.
    assert ui_fields("TrashedContent") == {"purge_after", "trash_id"}
    state = content_lifecycle.TrashedContent(
        ref="dlv_1",
        message="dlv_1 is in Trash, restorable until 2026-12-12 09:00 UTC.",
        purge_after=datetime(2026, 12, 12, 9, tzinfo=UTC),
        trash_id=None,
    )
    body = api_exception(
        404,
        "in_trash",
        state.message,
        details=state.model_dump(mode="json", include={"purge_after", "trash_id"}),
    ).detail
    error = ErrorResponse.model_validate({"error": body}).error
    assert error.details == {"purge_after": "2026-12-12T09:00:00Z", "trash_id": None}


def test_lifecycle_rule_service_models_represent_every_producer() -> None:
    from cognis.api.common import api_exception
    from cognis.api.models import ErrorResponse
    from cognis.core.content_lifecycle_rule_service import (
        LifecyclePreviewRequest,
        LifecycleRuleError,
        LifecycleRulePreview,
        LifecycleRuleView,
        LifecycleRunItemPage,
        LifecycleRunPage,
        PreviewGroup,
        PreviewSample,
        UseCount,
        _redacted_view,
        _run_view,
    )
    from cognis.core.content_lifecycle_rules import LifecycleRuleInput
    from cognis.store.models import ContentLifecycleRunRow

    now = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    instance = LifecycleRuleInput.model_validate(
        {
            "level": "instance",
            "mode": "default",
            "name": "Big unused exports",
            "conditions": {
                "all": [
                    {"field": "size_bytes", "op": "gt", "value": 50_000_000},
                    {"not": {"field": "owner_email", "op": "eq", "value": "bob@example.com"}},
                ]
            },
            "action": {"type": "trash_documents"},
        }
    )
    user = LifecycleRuleInput.model_validate(
        {
            "name": "Thin the journal",
            "state": "active",
            "conditions": {"field": "label.app", "op": "eq", "value": "journal"},
            "action": {
                "type": "trash_revisions",
                "keep_all_younger_than": "1d",
                "daily_for": 14,
                "monthly_for": 12,
                "timezone": "Europe/Prague",
            },
        }
    )
    counts = dict.fromkeys(
        (
            "matched",
            "planned",
            "trashed",
            "would_trash",
            "bytes",
            "stored_bytes",
            "skipped_in_use",
            "skipped_held",
            "skipped_not_ready",
            "skipped_changed",
            "failed",
            "capped",
            "regex_timeouts",
            "items_truncated",
            "duration_ms",
        ),
        1,
    )
    runs = [
        _run_view(
            ContentLifecycleRunRow(
                run_id=f"lcrun_{outcome}",
                sweep_id="lcs_1",
                rule_id="lcr_1",
                rule_revision=2,
                level="instance",
                owner_email=None,
                state=state,
                action="trash_documents",
                outcome=outcome,
                started_at=now,
                finished_at=now,
                **counts,
            )
        )
        for outcome, state in (
            ("completed", "active"),
            ("capped", "active"),
            ("not_ready", "monitor"),
        )
    ]
    page = LifecycleRunPage(runs=runs, next_cursor=f"{now.isoformat()}|lcrun_1")
    assert LifecycleRunPage.model_validate_json(page.model_dump_json()) == page

    views = [
        LifecycleRuleView(
            rule_id="lcr_1",
            level=data.level,
            owner_email=owner,
            mode=data.mode,
            state=data.state,
            name=data.name,
            position=0,
            conditions=data.conditions,
            action=data.action,
            revision=2,
            monitor_since=monitor_since,
            activation_allowed_at=now + timedelta(days=7) if monitor_since else None,
            editable=True,
            created_by="admin@example.com",
            created_at=now,
            updated_by="admin@example.com",
            updated_at=now,
            last_run=runs[0],
            trashed_this_month=4,
        )
        for data, owner, monitor_since in (
            (instance, None, now),
            (user, "alice@example.com", None),
        )
    ]
    # The read-only view a person gets of an instance rule that names owners.
    views.append(_redacted_view(views[0]))
    assert (views[-1].conditions, views[-1].conditions_redacted) == (None, True)
    for view in views:
        assert LifecycleRuleView.model_validate(json.loads(view.model_dump_json())) == view
    assert json.loads(views[0].model_dump_json())["conditions"]["all"][1] == {
        "not": {
            "field": "owner_email",
            "op": "eq",
            "value": "bob@example.com",
            "case_insensitive": False,
        }
    }

    for request in (
        {"rule": user.model_dump(mode="json", by_alias=True)},
        {"rule_id": "lcr_1", "scope": "instance"},
        {"rule": instance.model_dump(mode="json", by_alias=True), "rule_id": "lcr_1"},
    ):
        parsed = LifecyclePreviewRequest.model_validate(request)
        assert LifecyclePreviewRequest.model_validate_json(parsed.model_dump_json()) == parsed
        assert parsed.scope == request.get("scope", "mine")
    with pytest.raises(ValidationError):
        LifecyclePreviewRequest.model_validate({"scope": "mine"})

    preview = LifecycleRulePreview(
        scope="instance",
        rule_id=None,
        computed_at=now,
        ready=False,
        matched=3,
        planned=3,
        would_trash=1,
        original_bytes=10,
        stored_bytes=0,
        skipped_in_use=1,
        skipped_held=1,
        regex_timeouts=0,
        samples=[
            PreviewSample(
                content_kind="artifact",
                lineage_id="art_1",
                target_id="art_1",
                revision=None,
                title=None,
                owner_email="bob@example.com",
                action="trash_documents",
                decision=decision,
                original_bytes=10,
                stored_bytes=None,
                uses=[UseCount(user_kind="document", ref_kind="media", count=2)]
                if decision == "in_use"
                else [],
            )
            for decision in ("would_trash", "in_use", "held")
        ],
        groups=[
            PreviewGroup(
                owner_email="bob@example.com",
                content_kind="artifact",
                purpose="artifact_write",
                items=3,
                would_trash=1,
                original_bytes=10,
                stored_bytes=0,
            )
        ],
    )
    assert LifecycleRulePreview.model_validate_json(preview.model_dump_json()) == preview
    items = LifecycleRunItemPage.model_validate(
        {
            "items": [
                {
                    "item_id": f"lcrun_1:{index:06d}",
                    "run_id": "lcrun_1",
                    "content_kind": "deliverable",
                    "lineage_id": "dlv_1",
                    "target_id": "dlv_2",
                    "owner_email": "bob@example.com",
                    "action": "trash_revisions",
                    "outcome": outcome,
                    "reason": None,
                    "uses": [],
                    "trash_id": None,
                    "revision": 2,
                    "original_bytes": 10,
                    "created_at": now.isoformat(),
                }
                for index, outcome in enumerate(
                    (
                        "trashed",
                        "would_trash",
                        "blocked_in_use",
                        "held",
                        "not_ready",
                        "changed",
                        "failed",
                    )
                )
            ],
            "next_cursor": None,
        }
    )
    assert LifecycleRunItemPage.model_validate_json(items.model_dump_json()) == items

    refusal = LifecycleRuleError(
        409,
        "monitor_required",
        "Monitor first.",
        {"activation_allowed_at": (now + timedelta(days=7)).isoformat()},
    )
    body = api_exception(
        refusal.status, refusal.code, refusal.message, details=refusal.details
    ).detail
    error = ErrorResponse.model_validate({"error": body}).error
    assert (error.code, error.details) == ("monitor_required", refusal.details)
    # The person's read-only view of an instance rule carries no run figures.
    assert (views[-1].last_run, views[-1].trashed_this_month) == (None, None)


def test_lifecycle_rule_route_requests_round_trip() -> None:
    from cognis.api.routes.content_lifecycle_rules import (
        LifecycleRuleOrderRequest,
        LifecycleRuleUpdateRequest,
    )

    rule = {
        "name": "Old images",
        "state": "active",
        "conditions": {"field": "kind", "op": "eq", "value": "image"},
        "action": {"type": "trash_documents"},
    }
    update = LifecycleRuleUpdateRequest.model_validate({"rule": rule, "expected_revision": 3})
    assert LifecycleRuleUpdateRequest.model_validate_json(update.model_dump_json()) == update
    order = LifecycleRuleOrderRequest.model_validate({"level": "instance", "rule_ids": ["lcr_1"]})
    assert order.model_dump() == {"level": "instance", "rule_ids": ["lcr_1"]}
    with pytest.raises(ValidationError):
        LifecycleRuleUpdateRequest.model_validate({"rule": rule, "expected_revision": 0})
