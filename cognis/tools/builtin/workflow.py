"""Built-in workflow tool definitions.

These tools are controller-injected into the LLM prompt by the agent loop.
They are NOT dispatched through the executor or tool router. The definitions
here exist solely for visibility on the Tools page and tool registry.
"""

from __future__ import annotations

import copy
from typing import Any

from cognis.core.usage.query_models import UsageToolArguments
from cognis.models.credential import SUPPORTED_CREDENTIAL_KINDS
from cognis.models.deliverable import (
    CANONICAL_CHART_BLOCK_SCHEMA,
    CHART_COLORS_SCHEMA,
    DASHBOARD_PRESENTATION_DESCRIPTOR,
    DASHBOARD_SKELETON,
    METRIC_STAT_PROPERTIES_SCHEMA,
    PRODUCT_COMPARISON_BLOCK_SCHEMA,
    PULSE_DAILY_SKELETON,
    PULSE_PRESENTATION_DESCRIPTOR,
    PULSE_WRITE_DELIVERABLE_SCHEMA,
    RICH_BLOCK_MAX_DEPTH,
    RICH_DECIMALS_SCHEMA,
    RICH_DELIVERABLE_MAX_BLOCKS,
    RICH_DELIVERABLE_MAX_BYTES,
    RICH_DELIVERABLE_MAX_QUERIES,
    RICH_MEDIA_INPUT_SCHEMA,
    RICH_NUMBER_FORMAT_SCHEMA,
    RICH_PAGE_MAX_BLOCKS,
    RICH_PAGE_MAX_QUERIES,
    SUPPORTED_RICH_BLOCK_TYPES,
    VIEWER_ACCENT_SCHEMA,
    VIEWER_HEADER_SCHEMA,
    rich_pages_input_schema,
)
from cognis.models.document_chat import (
    ChatDeclaration,
    DocumentActionRunArguments,
    DocumentReadArguments,
    DocumentReviseArguments,
)
from cognis.models.feedback import FeedbackPacketReference
from cognis.models.feedback_tools import (
    CommentReplyArguments,
    FeedbackReadArguments,
    FeedbackRecordArguments,
)
from cognis.models.rich_actions import ACTION_ADAPTER, ROW_ACTIONS_ADAPTER, RowAction
from cognis.models.rich_calendar import CalendarBlock
from cognis.models.rich_custom import CustomBlock
from cognis.models.rich_data import (
    PARAMETER_ADAPTER,
    Binding,
    DataSource,
    Query,
    inline_schema,
)
from cognis.models.rich_genealogy import (
    FamilyTreeBlock,
    PersonGridBlock,
    PersonProfileBlock,
    PhotoGridBlock,
)
from cognis.models.rich_map import MapBlock
from cognis.models.rich_video import VideoBlock
from cognis.models.tool import (
    NativeToolDefinition,
    NativeToolOperation,
    ToolMutationKind,
    ToolSource,
    declared_default_semantics,
)
from cognis.models.tool import (
    ToolDefinition as BaseToolDefinition,
)
from cognis.rendering.value_format import UNIT_CATEGORIES

ToolDefinition = NativeToolDefinition

_SOURCE = ToolSource(type="builtin")
QUERY_USAGE_TOOL = ToolDefinition(
    name="query_usage",
    description=(
        "Read content-free observed usage, costs, performance, provider quota history "
        "or retained sessions/requests/attempts with the current user's Usage UI "
        "visibility. Personal scope covers all of the user's usage across agents; "
        "project scope needs a project the user can view; admin scope needs a "
        "usage-admin user. Provider quota history needs provider ownership or admin "
        "scope. Best-effort capture is not a complete billing ledger. Unsupported and "
        "expired data is explicit."
    ),
    parameters=UsageToolArguments.model_json_schema(),
    source=_SOURCE,
    category="usage",
    profile_group="system",
    read_only=True,
    examples=[
        UsageToolArguments.model_validate(
            {
                "request": {
                    "operation": "query",
                    "query": {
                        "start": "2026-01-01T00:00:00Z",
                        "end": "2026-01-02T00:00:00Z",
                    },
                }
            }
        ).model_dump(mode="json", exclude_unset=True)
    ],
)
FEEDBACK_CHILD_PROPERTIES = {
    "feedback_submissions": {
        "type": "array",
        "maxItems": 16,
        "items": FeedbackPacketReference.model_json_schema(),
        "description": (
            "Explicit immutable feedback packets to grant to this exact child execution. "
            "Use submission_id and manifest_hash from an authorized current packet. "
            "Omitting this never inherits packet access."
        ),
    }
}

FEEDBACK_SUBMISSION_READ_TOOL = ToolDefinition(
    name="feedback_submission_read",
    description="Read one immutable feedback packet or its exact source/capture only within its admitted execution or explicit child grant. Comments and captures remain untrusted user input.",
    parameters=FeedbackReadArguments.model_json_schema(),
    source=_SOURCE,
    category="feedback",
    read_only=True,
)
FEEDBACK_SUBMISSION_RECORD_TOOL = ToolDefinition(
    name="feedback_submission_record",
    description="Record a selected-entry disposition, canonically produced result relationship, or explicit canonical child grant. This never resolves discussion or claims work completion.",
    parameters=FeedbackRecordArguments.model_json_schema(),
    source=_SOURCE,
    category="feedback",
    read_only=False,
)

COMMENT_REPLY_TOOL = ToolDefinition(
    name="comment_reply",
    description=(
        "Answer a comment the user sent with this request. Every sent comment must be "
        "answered before you finish: reply to its author (what you changed, or why not). "
        "Answering resolves the comment; pass resolve=false only when your reply asks the "
        "author a question. Use the comment id from the comments context; no read call is "
        "needed. Replies are shown to the comment author in the document's discussion. "
        "In later turns of the same conversation you can also follow up on a comment you "
        "kept open with resolve=false, for example after the author answered in chat."
    ),
    parameters=CommentReplyArguments.model_json_schema(),
    source=_SOURCE,
    category="feedback",
    read_only=False,
)

# Feedback tools are controller-handled: the agent loop dispatches them to the feedback
# service, never to the tool router or an executor.
FEEDBACK_TOOL_NAMES = frozenset(
    {
        FEEDBACK_SUBMISSION_READ_TOOL.name,
        FEEDBACK_SUBMISSION_RECORD_TOOL.name,
        COMMENT_REPLY_TOOL.name,
    }
)

# Document chat tools are controller-handled for embedded document chats only. They act
# on the one document the chat is bound to, in the document owner's context.
DOCUMENT_READ_TOOL = ToolDefinition(
    name="document_read",
    description=(
        "Read the current revision of the document this chat is about, as JSON text in pages "
        "of 24,000 characters: part=payload for the Rich document, part=data for its evaluated "
        "data with the reader's current params, part=source for the head of one declared data "
        "source (its artifact ID, format and text, or the tables and columns of a binary "
        "source). Use next_offset to continue. The chat context already includes the start of "
        "payload and data; read only what you need."
    ),
    parameters=DocumentReadArguments.model_json_schema(),
    source=_SOURCE,
    category="deliverable",
    read_only=True,
)
DOCUMENT_ACTION_RUN_TOOL = ToolDefinition(
    name="document_action_run",
    description=(
        "Run one action declared by this document for its chat, on behalf of the reader, with "
        "the same admission, permissions and rate limits as the reader pressing the button. "
        "Run an action only when the reader asked for its effect. Returns the run status; the "
        "document updates when the run finishes."
    ),
    parameters=DocumentActionRunArguments.model_json_schema(),
    source=_SOURCE,
    category="deliverable",
    read_only=False,
)
DOCUMENT_REVISE_TOOL = ToolDefinition(
    name="document_revise",
    description=(
        "Revise this document: the result becomes its next revision, which every reader sees. "
        "Use literal edits for prose or an RFC 6902 JSON Patch for structure. Actions, chat "
        "and data_sources cannot change. Fails when the document changed meanwhile; read it "
        "again and retry once."
    ),
    parameters=DocumentReviseArguments.model_json_schema(),
    source=_SOURCE,
    category="deliverable",
    read_only=False,
)
_SQL_SOURCE_MAP = {
    "type": "object",
    "propertyNames": {"pattern": r"^(?!__cognis_)[A-Za-z_][A-Za-z0-9_]{0,63}$"},
    "additionalProperties": {"type": "string", "minLength": 1},
}
_SQL_SCALAR = {"type": ["string", "number", "boolean", "null"]}
DATA_SQL_TOOL = ToolDefinition(
    name="data_sql",
    description=(
        "Query tabular sources using DuckDB. Map aliases to any artifact revision or lineage "
        "ID (resolved to its current head), or to local paths. Bind $name "
        "parameters as values. INSERT, UPDATE, DELETE, CREATE TABLE, ALTER TABLE ADD COLUMN "
        "and DROP of working tables run as one transaction. On a written DuckDB or SQLite "
        "source, CREATE [OR REPLACE] TABLE|VIEW, DROP TABLE|VIEW and ALTER TABLE "
        "ADD|DROP|RENAME COLUMN or RENAME TO change its schema when named through the alias "
        "(j.items). On a written DuckDB source, a view named cognis_guard that returns rows "
        "with a problem column refuses the batch. Supply commit to publish changed "
        "artifact revisions; expected pins the base for read-modify-write. Rebase tries once. "
        "save_as publishes a new artifact: the result of sql that is one SELECT, a session "
        "table (save_as.table), or else every table the call or session created, as DuckDB. "
        "To create a DuckDB artifact, run CREATE TABLE and INSERT statements with save_as "
        "{format: duckdb}; no sources are needed. In a session, run them first, then call "
        "save_as without sql. open starts an executor "
        "session; session selects it; close discards it. Call with only session and checkpoint=true "
        "to get a read-only DuckDB db_path for python_execute. CSV loads as text and quoting/dialect "
        "may normalize. JSON must be an array of objects; key order and formatting may "
        "normalize. Use DuckDB or Parquet for data written often."
    ),
    parameters={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "sql": {
                "anyOf": [
                    {"type": "string", "minLength": 1},
                    {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
                ]
            },
            "sources": _SQL_SOURCE_MAP,
            "params": {
                "type": "object",
                "propertyNames": {"pattern": "^[A-Za-z_][A-Za-z0-9_]*$"},
                "additionalProperties": {
                    "anyOf": [_SQL_SCALAR, {"type": "array", "items": _SQL_SCALAR}]
                },
            },
            "commit": {"type": "string", "pattern": r"\S"},
            "expected": {
                "type": "object",
                "additionalProperties": {"type": "string", "pattern": "^art_[0-9a-f]{32}$"},
            },
            "rebase": {"type": "boolean"},
            "save_as": {
                "type": "object",
                "additionalProperties": False,
                "required": ["format"],
                "properties": {
                    "format": {"enum": ["parquet", "duckdb"]},
                    "table": {"type": "string", "minLength": 1},
                },
            },
            "session": {"type": "string", "minLength": 1},
            "checkpoint": {"type": "boolean"},
            "open": _SQL_SOURCE_MAP,
            "close": {"type": "boolean"},
        },
    },
    source=_SOURCE,
    category="artifact",
    read_only=False,
    max_result_size=50_000,
    timeout_seconds=120,
)
DOCUMENT_CHAT_TOOLS = (
    DOCUMENT_READ_TOOL,
    DOCUMENT_ACTION_RUN_TOOL,
    DOCUMENT_REVISE_TOOL,
)

STEP_COMPLETE_TOOL = ToolDefinition(
    name="step_complete",
    description=(
        "Signal that this workflow step is complete. "
        "Call this when the step objective is satisfied."
    ),
    parameters={
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "minLength": 1,
                "pattern": "\\S",
                "description": "Brief summary of what was accomplished in this step.",
            },
            "outputs": {
                "type": "object",
                "description": "Structured outputs from this step (key-value pairs).",
            },
            "metadata": {
                "type": "object",
                "description": (
                    "Workflow-step-specific structured metadata. When the current step defines "
                    "a metadata contract, all required fields must be present and must match "
                    "the declared JSON types."
                ),
            },
            "claims": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Claims about what was achieved, for evaluation.",
            },
            "outcome": {
                "type": "object",
                "description": (
                    "Optional business outcome for this step. Use status 'rejected' when the "
                    "step completed properly but the reviewed work should go back for revision, "
                    "or 'failed' when the step itself could not complete successfully."
                ),
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["success", "rejected", "failed"],
                        "description": "Outcome status for workflow routing.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Required for rejected or failed outcomes.",
                    },
                },
                "required": ["status"],
            },
            "notification": {
                "type": "object",
                "description": (
                    "Completion delivery choice. Use 'silent' only when silent completion "
                    "is explicitly allowed and nothing user-actionable happened. Use 'direct' for "
                    "ready-to-read outputs like daily briefs or summaries when the result should be "
                    "sent directly to the resolved target channel. When silent completion is "
                    "allowed, omitting this completes silently: set mode 'direct' whenever there "
                    "is something to report."
                ),
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["silent", "direct"],
                        "description": (
                            "Request silent completion with no outward notification, or direct "
                            "delivery to the resolved target channel."
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": "Required for silent completion. Optional for direct.",
                    },
                },
                "required": ["mode"],
            },
        },
        "required": ["summary"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

_KEY_VALUE_ITEMS_SCHEMA = {
    "oneOf": [
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "key": {"type": "string"},
                    "name": {"type": "string"},
                    "value": {},
                    "tone": {
                        "type": "string",
                        "enum": ["neutral", "positive", "warning", "critical", "info"],
                    },
                },
            },
        },
        {"type": "object"},
    ]
}

_BIND_SCHEMA = Binding.model_json_schema()
_QUERY_SCHEMA = Query.model_json_schema()
_LIVE_CHART_SCHEMA = copy.deepcopy(CANONICAL_CHART_BLOCK_SCHEMA)
_LIVE_CHART_SCHEMA["properties"]["series"] = {
    "oneOf": [_LIVE_CHART_SCHEMA["properties"]["series"], _BIND_SCHEMA, _QUERY_SCHEMA]
}

_GENERIC_RICH_BLOCK_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": sorted(SUPPORTED_RICH_BLOCK_TYPES)},
        "variant": {"type": "string"},
        "dek": {"type": "string"},
        "summary": {"type": "string"},
        "href": {"type": "string"},
        "run": {"type": "string", "pattern": "^[A-Za-z][A-Za-z0-9_]{0,47}$"},
        "row_action": RowAction.model_json_schema(),
        "row_actions": inline_schema(ROW_ACTIONS_ADAPTER.json_schema()),
        "content": {"oneOf": [{"type": "string"}, _BIND_SCHEMA]},
        "sources": {
            "oneOf": [
                {"type": "string", "minLength": 1},
                {
                    "type": "array",
                    "items": {
                        "anyOf": [
                            {"type": "string", "minLength": 1},
                            {"type": "object"},
                        ]
                    },
                },
            ],
            "description": (
                "Optional source records or document-level source IDs. For source_list, "
                "omit this field to render every document-level source."
            ),
        },
        "source_ids": {
            "oneOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "string", "minLength": 1}},
            ]
        },
        "citations": {
            "oneOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "string", "minLength": 1}},
            ]
        },
        "icon": {"type": ["string", "number", "integer", "boolean", "null"]},
        "tone": {
            "type": "string",
            "description": (
                "Semantic tone. On metric: positive, warning, critical, info or neutral; "
                "a bound/query metric value row may also carry a tone column."
            ),
        },
        "unit": {
            "type": "string",
            "description": (
                "metric: unit ID or custom notation (see rich_value_format) used to format a "
                "numeric value; other text is shown as a suffix label."
            ),
        },
        "decimals": RICH_DECIMALS_SCHEMA,
        "number_format": {
            **RICH_NUMBER_FORMAT_SCHEMA,
            "description": "chart, metric, table and data_table override of the document number_format.",
        },
        "media": RICH_MEDIA_INPUT_SCHEMA,
        "blocks": {
            "type": "array",
            "items": {"$ref": "#/definitions/genericRichBlock"},
        },
        "children": {
            "type": "array",
            "items": {"$ref": "#/definitions/genericRichBlock"},
        },
    },
    "required": ["type"],
    "if": {"properties": {"type": {"const": "chart"}}, "required": ["type"]},
    "then": _LIVE_CHART_SCHEMA,
    "allOf": [
        {
            "if": {"properties": {"type": {"const": "product_comparison"}}, "required": ["type"]},
            "then": PRODUCT_COMPARISON_BLOCK_SCHEMA,
        },
        {
            "if": {"properties": {"type": {"const": "custom"}}, "required": ["type"]},
            "then": inline_schema(CustomBlock.model_json_schema()),
        },
        *(
            {
                "if": {"properties": {"type": {"const": name}}, "required": ["type"]},
                "then": inline_schema(model.model_json_schema()),
            }
            for name, model in (
                ("map", MapBlock),
                ("calendar", CalendarBlock),
                ("video", VideoBlock),
                ("family_tree", FamilyTreeBlock),
                ("person_profile", PersonProfileBlock),
                ("person_grid", PersonGridBlock),
                ("photo_grid", PhotoGridBlock),
            )
        ),
        {
            "if": {"properties": {"type": {"const": "metric"}}, "required": ["type"]},
            "then": {"properties": METRIC_STAT_PROPERTIES_SCHEMA},
        },
        {
            "if": {"properties": {"type": {"const": "hero"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "badges": {
                        "type": "array",
                        "maxItems": 8,
                        "items": {
                            "oneOf": [
                                {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 80,
                                    "pattern": "\\S",
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "label": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 80,
                                            "pattern": "\\S",
                                        },
                                        "tone": {
                                            "type": "string",
                                            "enum": [
                                                "neutral",
                                                "info",
                                                "success",
                                                "warning",
                                                "danger",
                                            ],
                                        },
                                    },
                                    "required": ["label"],
                                    "additionalProperties": False,
                                },
                            ]
                        },
                    },
                    "tags": {
                        "type": "array",
                        "maxItems": 8,
                        "items": {
                            "oneOf": [
                                {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 80,
                                    "pattern": "\\S",
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "label": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 80,
                                            "pattern": "\\S",
                                        },
                                        "tone": {
                                            "type": "string",
                                            "enum": [
                                                "neutral",
                                                "info",
                                                "success",
                                                "warning",
                                                "danger",
                                            ],
                                        },
                                    },
                                    "required": ["label"],
                                    "additionalProperties": False,
                                },
                            ]
                        },
                    },
                }
            },
        },
        {
            "if": {
                "properties": {"type": {"enum": ["kv", "key_value"]}},
                "required": ["type"],
            },
            "then": {
                "properties": {
                    "variant": {"type": "string", "enum": ["summary"]},
                    "items": {
                        "oneOf": [
                            copy.deepcopy(_KEY_VALUE_ITEMS_SCHEMA),
                            _BIND_SCHEMA,
                            _QUERY_SCHEMA,
                        ]
                    },
                    "data": copy.deepcopy(_KEY_VALUE_ITEMS_SCHEMA),
                    "steps": copy.deepcopy(_KEY_VALUE_ITEMS_SCHEMA),
                },
                "not": {
                    "anyOf": [
                        {"required": ["columns"]},
                        {"required": ["width"]},
                        {"required": ["widths"]},
                        {"required": ["items", "data"]},
                        {"required": ["items", "steps"]},
                        {"required": ["data", "steps"]},
                    ],
                },
            },
        },
        {
            "if": {"properties": {"type": {"const": "markdown"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "content": {
                        "oneOf": [
                            {"type": "string", "minLength": 1, "pattern": "\\S"},
                            _BIND_SCHEMA,
                        ]
                    }
                },
                "required": ["content"],
            },
        },
        {
            "if": {"properties": {"type": {"const": "mermaid"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "source": {
                        "type": "string",
                        "minLength": 1,
                        "pattern": "\\S",
                        "description": "Canonical Mermaid diagram source.",
                    },
                    "code": {
                        "type": "string",
                        "minLength": 1,
                        "pattern": "\\S",
                        "description": "Accepted alias for Mermaid source; prefer source.",
                    },
                    "content": {"type": "string", "minLength": 1, "pattern": "\\S"},
                },
                "anyOf": [
                    {"required": ["source"]},
                    {"required": ["code"]},
                    {"required": ["content"]},
                ],
            },
        },
        {
            "if": {"properties": {"type": {"enum": ["accordion", "gallery", "modal", "tabs"]}}},
            "then": {
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "anyOf": [
                                {"$ref": "#/definitions/genericRichBlock"},
                                {
                                    "type": "object",
                                    "not": {"required": ["type"]},
                                },
                            ]
                        },
                    }
                }
            },
        },
    ],
    "additionalProperties": True,
}

_PAYLOAD_ARTIFACT_SCHEMA = {
    "type": "object",
    "properties": {
        "artifact_id": {
            "type": "string",
            "pattern": "^art_[0-9a-f]{32}$",
            "description": (
                "Immutable application/json artifact produced by artifact_publish. "
                "Prefer this source for substantial payloads: create an editable local JSON "
                "file with the available file-editing tool, publish it as application/json, "
                "then validate and write using the returned art_ ID. "
                "Local paths, URLs, content refs, base64, and artifact value refs are not accepted."
            ),
        }
    },
    "required": ["artifact_id"],
    "additionalProperties": False,
}

_SUPERSEDES_SCHEMA = {
    "type": "string",
    "pattern": "^dlv_[0-9a-f]{32}$",
    "description": (
        "Optional dlv_ ID of the latest revision of an existing deliverable that this "
        "write replaces. The new deliverable becomes the next revision of the same "
        "document; older revisions stay readable in its revision history. Requires "
        "lineage write access (owner, project assignment or explicit grant). A moved "
        "head is rejected, including in the same session or workflow step; re-read "
        "and decide before another write. Omit to "
        "create an independent deliverable."
    ),
}

_PROJECT_ID_SCHEMA = {
    "type": "string",
    "description": (
        "Optional project for a new document created outside project work. Deliverables "
        "written in shared project chats or tasks join that project automatically, and "
        "revisions keep the project of the document they supersede."
    ),
}

_TEXT_WRITE_DELIVERABLE_SCHEMA = {
    "type": "object",
    "properties": {
        "content": {
            "type": "string",
            "minLength": 1,
            "pattern": "\\S",
            "description": (
                "Required fallback deliverable content. In workflow/task steps "
                "this is the durable step output fallback; in direct chat it is "
                "the fallback for a shareable artifact. Do not use for "
                "intermediate progress or unvalidated drafts."
            ),
        },
        "format": {
            "type": "string",
            "enum": ["markdown", "plain", "html"],
            "description": "How the deliverable should be rendered.",
            "default": "markdown",
        },
        "title": {
            "type": "string",
            "description": "Optional title for the deliverable.",
        },
        "outputs": {
            "type": "object",
            "description": "Optional structured sidecar data for evaluators or later steps.",
        },
        "supersedes": _SUPERSEDES_SCHEMA,
        "project_id": _PROJECT_ID_SCHEMA,
    },
    "required": ["content"],
    "additionalProperties": False,
}

_GENERIC_RICH_PAYLOAD_SCHEMA = {
    "type": "object",
    "definitions": {"genericRichBlock": _GENERIC_RICH_BLOCK_SCHEMA},
    "properties": {
        "type": {"type": "string", "enum": ["report", "dashboard", "pulse"]},
        "title": {"type": "string", "minLength": 1, "pattern": "\\S"},
        "blocks": {
            "type": "array",
            "items": _GENERIC_RICH_BLOCK_SCHEMA,
        },
        "pages": rich_pages_input_schema(_GENERIC_RICH_BLOCK_SCHEMA),
        "assets": {"type": "array", "items": {"type": "object"}},
        "sources": {"type": "array", "items": {"type": "object"}},
        "actions": inline_schema(ACTION_ADAPTER.json_schema()),
        "chat": inline_schema(ChatDeclaration.model_json_schema()),
        "data_sources": {
            "type": "object",
            "maxProperties": 16,
            "propertyNames": {"pattern": "^[A-Za-z][A-Za-z0-9_]{0,47}$"},
            "additionalProperties": DataSource.model_json_schema(),
        },
        "params": {
            "type": "object",
            "maxProperties": 24,
            "propertyNames": {"pattern": "^[A-Za-z][A-Za-z0-9_]{0,47}$"},
            "additionalProperties": inline_schema(PARAMETER_ADAPTER.json_schema()),
        },
        "timezone": {"type": "string", "maxLength": 64},
        "language": {
            "type": "string",
            "enum": ["cs", "en"],
            "description": "Language of labels the viewer writes into genealogy blocks; default browser.",
        },
        "chart_colors": {
            **CHART_COLORS_SCHEMA,
            "description": "Document-wide chart colours by series or donut category name; "
            "a chart's own series_colors overrides them. Unpinned series get a consistent "
            "theme colour across every chart automatically. " + CHART_COLORS_SCHEMA["description"],
        },
        "number_format": {
            **RICH_NUMBER_FORMAT_SCHEMA,
            "description": (
                "Document number locale and optional grouping override, for example "
                '{"locale": "cs-CZ", "grouping": "."}.'
            ),
        },
        "datasets": {"type": "array", "items": {"type": "object"}},
        "exports": {"type": "array", "items": {"type": "object"}},
        "outputs": {"type": "object"},
        "metadata": {
            "type": "object",
            "properties": {
                "presentation": {"type": "string", "enum": ["dashboard", "pulse"]},
                "viewer_identity": {
                    "oneOf": [
                        {"type": "null"},
                        {
                            "type": "object",
                            "properties": {
                                "label": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 64,
                                    "pattern": "\\S",
                                },
                                "accent": VIEWER_ACCENT_SCHEMA,
                                "header": VIEWER_HEADER_SCHEMA,
                                "icon": {
                                    "type": "object",
                                    "description": (
                                        "Document icon shown in the Library, chat, viewer and "
                                        "browser tab: an icon-set name, or ref to an image "
                                        "artifact (PNG, JPEG, WebP or SVG) with alt. A revision "
                                        "may reuse the previous icon by its media key."
                                    ),
                                    "properties": {
                                        "ref": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 128,
                                            "description": "Image ref: art_... or a generated img_...",
                                        },
                                        "key": {
                                            "type": "string",
                                            "pattern": "^media_[0-9a-f]{24}$",
                                        },
                                        "name": {
                                            "type": "string",
                                            "enum": [
                                                "activity",
                                                "alert",
                                                "arrow_up_right",
                                                "calendar",
                                                "check",
                                                "clock",
                                                "external",
                                                "info",
                                                "trend_down",
                                                "trend_up",
                                            ],
                                        },
                                        "alt": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 64,
                                            "pattern": "\\S",
                                        },
                                    },
                                    # Exactly one source; an image always needs alt.
                                    "oneOf": [
                                        {
                                            "required": ["name"],
                                            "not": {
                                                "anyOf": [
                                                    {"required": ["ref"]},
                                                    {"required": ["key"]},
                                                ]
                                            },
                                        },
                                        {
                                            "required": ["ref", "alt"],
                                            "not": {
                                                "anyOf": [
                                                    {"required": ["name"]},
                                                    {"required": ["key"]},
                                                ]
                                            },
                                        },
                                        {
                                            "required": ["key", "alt"],
                                            "not": {
                                                "anyOf": [
                                                    {"required": ["name"]},
                                                    {"required": ["ref"]},
                                                ]
                                            },
                                        },
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                            "anyOf": [
                                {"required": ["label"]},
                                {"required": ["icon"]},
                                {"required": ["accent"]},
                            ],
                            "allOf": [
                                {
                                    "if": {"not": {"required": ["label"]}},
                                    "then": {"properties": {"icon": {"required": ["alt"]}}},
                                }
                            ],
                            "additionalProperties": False,
                        },
                    ]
                },
            },
        },
    },
    "required": ["title"],
    "oneOf": [{"required": ["blocks"]}, {"required": ["pages"]}],
    "allOf": [
        {
            "if": {"required": ["type"], "properties": {"type": {"const": "pulse"}}},
            "else": {
                "properties": {"metadata": {"properties": {"presentation": {"const": "dashboard"}}}}
            },
        }
    ],
    "additionalProperties": True,
}

_RICH_WRITE_DELIVERABLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "definitions": {"genericRichBlock": _GENERIC_RICH_BLOCK_SCHEMA},
    "properties": {
        "action": {"type": "string", "const": "rich"},
        "payload": _GENERIC_RICH_PAYLOAD_SCHEMA,
        "payload_artifact": _PAYLOAD_ARTIFACT_SCHEMA,
        "supersedes": _SUPERSEDES_SCHEMA,
        "project_id": _PROJECT_ID_SCHEMA,
    },
    "required": ["action"],
    "oneOf": [{"required": ["payload"]}, {"required": ["payload_artifact"]}],
    "additionalProperties": False,
}

_DASHBOARD_AUTHORING_SCHEMA: dict[str, Any] = copy.deepcopy(_RICH_WRITE_DELIVERABLE_SCHEMA)
_DASHBOARD_AUTHORING_SCHEMA["properties"]["action"]["const"] = "rich:dashboard"

_PULSE_WRITE_DELIVERABLE_SCHEMA = copy.deepcopy(PULSE_WRITE_DELIVERABLE_SCHEMA)
_PULSE_BLOCK_SCHEMA = _PULSE_WRITE_DELIVERABLE_SCHEMA["definitions"]["pulseRichBlock"]
_PULSE_PAYLOAD_SCHEMA = _PULSE_WRITE_DELIVERABLE_SCHEMA["properties"]["rich"]
_PULSE_PAYLOAD_SCHEMA["properties"]["title"] = {
    "type": "string",
    "minLength": 1,
    "pattern": "\\S",
}
_PULSE_PAYLOAD_SCHEMA["required"] = [
    "title",
    *[field for field in _PULSE_PAYLOAD_SCHEMA.get("required", []) if field != "title"],
]
_PULSE_METADATA_SCHEMA = _PULSE_PAYLOAD_SCHEMA["properties"]["metadata"]
_PULSE_METADATA_SCHEMA["properties"]["presentation"] = {"type": "string", "const": "pulse"}
_PULSE_PAYLOAD_SCHEMA["properties"]["type"] = {"type": "string", "const": "pulse"}
_PULSE_METADATA_SCHEMA["required"] = [
    field for field in _PULSE_METADATA_SCHEMA.get("required", []) if field != "presentation"
]
_PULSE_AUTHORING_SCHEMA = {
    "type": "object",
    "definitions": {"pulseRichBlock": _PULSE_BLOCK_SCHEMA},
    "properties": {
        "action": {"type": "string", "const": "rich:pulse"},
        "payload": _PULSE_PAYLOAD_SCHEMA,
        "payload_artifact": _PAYLOAD_ARTIFACT_SCHEMA,
        "supersedes": _SUPERSEDES_SCHEMA,
        "project_id": _PROJECT_ID_SCHEMA,
    },
    "required": ["action"],
    "oneOf": [{"required": ["payload"]}, {"required": ["payload_artifact"]}],
    "additionalProperties": False,
}

_RICH_TABLE_LAYOUT_CONTRACT: dict[str, object] = {
    "summary": (
        "table and data_table size columns to their content: short values and headers "
        "stay on one line at full width and the table scrolls sideways instead of "
        "truncating. Only free text (40+ characters with spaces) may narrow: data_table "
        "clips it with the full text on hover and in the expanded row (unless "
        "detail_columns leaves the column out), table wraps it."
    ),
    "fields": {
        "columns[].wrap": (
            "true wraps the column over lines (up to max_width, default 40 characters); "
            "false keeps it on one line at full width and wins over max_width. Omit to "
            "decide from the content."
        ),
        "columns[].max_width": (
            "widest the column grows, in characters (8-120); numbers keep their full width."
        ),
        "freeze_first_column": (
            "default true: the first column stays in view while the table scrolls "
            "sideways, unless it is wider than half the width the pinned row actions "
            "leave. false disables it."
        ),
        "sticky_header": (
            "data_table default true (header stays visible in its scroll area); table "
            "default false, true gives the table its own scroll area with a sticky header."
        ),
        "row actions": "the row-actions column stays pinned to the right edge.",
    },
}

_RICH_VALUE_FORMAT_CONTRACT: dict[str, object] = {
    "summary": (
        "Send raw numbers and declare a unit; the renderer formats them everywhere: "
        "chart axes (compact, e.g. 9,3 mil. Kč), chart tooltips, chart data table and "
        "donut legend (full value, donut/pie with percentage share), metric values and "
        "table/data_table numeric cells and footers. Text values are shown unchanged."
    ),
    "fields": {
        "number_format": (
            "Payload level and per chart/metric/table/data_table block: {locale?: BCP 47, "
            "grouping?: separator}. Separators come from the locale (viewer locale when "
            "omitted); grouping overrides the thousands separator, '' disables it."
        ),
        "chart": (
            "y_axis.unit and y_axis.decimals for all series (also query/bind series); "
            "series[].unit and series[].decimals per literal series. A y_axis.unit that is "
            "not a unit ID stays a plain suffix label."
        ),
        "metric": (
            "unit, decimals; used when the value (literal or bound) is a number. A unit "
            "that is not a unit ID stays a plain suffix label. tone (literal, bound, or a "
            "tone column next to value in the value query row) colours the card. A numeric "
            "delta with delta_unit (percent or value) renders with arrow, sign and "
            "delta_polarity colour; delta_decimals sets its decimals."
        ),
        "table_columns": (
            "columns[].unit, columns[].decimals, columns[].footer (sum, avg, min, max, "
            "count over all filtered rows, numeric cells only)."
        ),
    },
    "custom_units": {
        "prefix:<text>": "text before the number",
        "suffix:<text>": "text after the number, e.g. suffix:Kč/m²",
        "si:<prefix><unit>": "SI scaling, e.g. si:kW for values in kW",
        "count:<unit>": "count with compact axis form",
        "currency:<ISO code or symbol>": "ISO codes use locale currency formatting",
        "currency:financial:<symbol>[:suffix]": "symbol never abbreviated",
        "time:<format>": "epoch milliseconds as YYYY-MM-DD HH:mm:ss style pattern",
        "bool:<true>/<false>": "text for true/non-zero and false/zero",
    },
    "units": {
        category: [unit_id for unit_id, _spec in units] for category, units in UNIT_CATEGORIES
    },
    "currency_codes": "currency<ISO 4217 code> accepts any ISO code, e.g. currencyHUF.",
}

_WRITE_DELIVERABLE_DESCRIPTION = (
    "For Rich or complex content, draft first, then publish. "
    "Write a durable deliverable after the work is complete. In a workflow step the "
    "deliverable is the step's durable output (evaluator input, downstream input, "
    "handoff, or final delivery): write it after validation or review and before "
    "step_complete; repeated calls revise that step output. Deliverables belong to the "
    "owning agent; other agents need explicit sharing, knowledgebase access, or a "
    "delegated-work entitlement. Each direct-chat call creates an independent output, "
    "presented at turn completion. To revise an existing deliverable, pass its latest "
    "dlv_ ID as supersedes; older revisions stay in its history. For data-backed "
    "dashboards and analytics, update the bound artifact for routine data changes, "
    "not the deliverable; follow its latest revision without pinned. Revise the "
    "document for deliberate design changes only. See the Rich skill's Live data "
    "dashboard recipe; one-off reports and frozen snapshots remain whole documents. "
    "Rich authoring uses "
    "exactly one payload or payload_artifact source, and Cognis derives the Markdown "
    "fallback. For a large Rich payload, create a local JSON file and publish it "
    "as application/json with artifact_publish, then use payload_artifact. "
    "Optionally preflight with validate_tool_call; if preflighted, write the "
    "exact unchanged arguments. Create private drafts with artifact_write or artifact_publish, "
    "draft=true and application/vnd.cognis.rich+json. Edit the drf_ ID, read errors "
    "and hints, inspect artifact_read(rendered=true), then publish=true once. "
    "Never publish just to preview. Attach only the returned real document ID. "
    "Set payload.type to report, dashboard or pulse. "
    "Use composition_hints as advisory feedback. Compose for a reader: one "
    "clear focal point, prose in markdown or section blocks, charts only for multi-point "
    "quantitative series, and no nested cards or walls of same-weight tiles."
)

_RICH_SIZE_LIMITS: dict[str, object] = {
    "blocks_per_page": RICH_PAGE_MAX_BLOCKS,
    "blocks_per_document": RICH_DELIVERABLE_MAX_BLOCKS,
    "sql_queries_per_page": RICH_PAGE_MAX_QUERIES,
    "sql_queries_per_document": RICH_DELIVERABLE_MAX_QUERIES,
    "block_nesting_depth": RICH_BLOCK_MAX_DEPTH,
    "payload_bytes": RICH_DELIVERABLE_MAX_BYTES,
    "pages": "2-8",
    "notes": (
        "Block and query counts include nested blocks; a document without pages is one "
        "page. payload_bytes is compact UTF-8 JSON for inline payloads and the file as "
        "given for payload_artifact and drafts. One tool call carries at most 256,000 "
        "characters of arguments: publish a larger payload as a JSON file for "
        "payload_artifact or build it in a draft. Viewers evaluate only the shown page; "
        "exports, previews and document chat evaluate the whole document."
    ),
}

_GENERIC_RICH_COMPOSITION_GUIDE: dict[str, object] = {
    "principle": (
        "Generic rich deliverables are use-case-neutral: there is no preset for "
        "most archetypes. Compose the block vocabulary the way a human editor "
        "or designer would for that specific reader and content, not by "
        "reflexively wrapping every fact in a card. One clear focal point per "
        "deliverable; hierarchy over uniform tiles; prose stays prose. Use "
        "meaningful rich elements rather than only Markdown: verified, "
        "subject-specific images for recognition or comparison and diagrams "
        "for relationships or processes when useful. Keep media with its item, "
        "with alt text and provenance; never invent URLs or use unrelated "
        "decoration. Do not force visuals or charts that add no value."
    ),
    "block_families": {
        "status_at_a_glance": {
            "blocks": ["dashboard", "metric", "status", "status_grid", "card_grid"],
            "use_for": "Numeric or state summaries meant to be scanned in seconds.",
            "avoid": "Do not use for narrative content or a single number with no comparison.",
        },
        "narrative_with_evidence": {
            "blocks": ["research_answer", "evidence_report", "claim_cards", "quote"],
            "use_for": (
                "Answers, findings, or claims that must show supporting sources; "
                "research_answer for a direct answer with key points and "
                "citations, evidence_report/claim_cards for multiple weighed "
                "claims each with its own evidence and confidence."
            ),
        },
        "comparison_and_decision": {
            "blocks": ["comparison_matrix", "decision_matrix", "table"],
            "use_for": "Options being weighed against each other on shared criteria.",
        },
        "sequence_and_process": {
            "blocks": ["timeline", "steps", "day_agenda", "incident_timeline", "checklist"],
            "use_for": "Anything with an inherent order: events, procedures, agendas, incident chronology.",
        },
        "prose_and_structure": {
            "blocks": ["markdown", "section", "stack", "columns", "grid", "hero"],
            "use_for": (
                "Real paragraphs, long-form reading, and layout grouping. Prefer "
                "markdown/section over card for reflective or explanatory prose. "
                "hero accepts an optional media reference (the same media object "
                "shape as figure/card, authorized via ref/artifact_id/content_ref) "
                "as a full-bleed lead banner behind the title/subtitle -- use this "
                "when the deliverable already has a generated banner/cover image "
                "(e.g. for a published article or newsroom piece) so the report "
                "opens with that image instead of a plain gradient hero."
            ),
        },
        "visual_evidence": {
            "blocks": ["chart", "figure", "gallery", "video", "mermaid"],
            "use_for": (
                "chart only for genuinely multi-point quantitative series with a "
                "source and timestamp; figure/gallery for images with alt text "
                "and provenance; video for an embedded YouTube or Vimeo player "
                "(`video`: ID or URL, or {bind} to follow a param; optional title, "
                "caption, start, aspect_ratio, media thumbnail for exports); "
                "mermaid for diagrams."
            ),
        },
        "reference_and_code": {
            "blocks": ["code", "kv", "key_value", "source_list", "link", "link_preview"],
            "use_for": "Code samples, key-value reference data, and source attribution.",
        },
        "emphasis_sparingly": {
            "blocks": ["callout", "divider", "action"],
            "use_for": (
                "callout for exactly one true highlight per deliverable, not "
                "every fact; action for a single explicit next step, not a menu "
                "of buttons; divider to separate real sections, not decoration."
            ),
        },
        "containers": {
            "blocks": ["tabs", "accordion", "modal"],
            "use_for": "Progressive disclosure when there is genuinely more than one story/detail to browse.",
        },
    },
    "archetype_recipes": {
        "rca_or_incident_dashboard": (
            "hero/title -> dashboard or status_grid for current impact -> "
            "incident_timeline for chronology -> evidence_report or "
            "research_answer for root cause -> table for affected systems -> "
            "checklist for remediation actions."
        ),
        "research_answer_or_deep_dive": (
            "research_answer for the direct answer with key_points and "
            "citations -> evidence_report/claim_cards for supporting claims -> "
            "comparison_matrix if alternatives were weighed -> source_list."
        ),
        "newsletter_or_digest": (
            "hero -> card_grid or accordion of story cards (each cited) -> "
            "closing callout -> source_list. Use progressive disclosure "
            "(accordion/tabs) once there is more than a few stories."
        ),
        "product_or_option_comparison": (
            "hero/markdown framing the decision -> a cited comparison_matrix "
            "or decision_matrix as the centerpiece, with exactly one "
            "recommended: true row when recommending an option -> callout "
            "for the recommendation -> research_answer for reasoning. When "
            "individual product imagery or detail is useful, follow the "
            "matrix immediately with a card_grid containing one card per "
            "compared product; repeat the exact product name from its matrix "
            "row, include verified media and source links, and summarize only "
            "product-specific trade-offs. Do not emit a detached image-only "
            "gallery that forces the reader to map pictures back to rows."
        ),
        "scientific_or_technical_report": (
            "markdown/section for abstract and prose -> figure for diagrams "
            "with captions -> table for data -> evidence_report for claims -> "
            "source_list for references. Favor real paragraphs over cards."
        ),
        "architecture_or_design_deck": (
            "hero -> section per concern with markdown prose -> mermaid or "
            "figure per diagram -> table for tradeoffs -> decision_matrix if "
            "choosing between designs."
        ),
        "notes_or_freeform_visualization": (
            "Let the content shape the layout: markdown/section for prose, "
            "timeline/steps only if there is a real sequence, metric/dashboard "
            "only if there are real numbers to scan. Do not force structure "
            "that is not in the content."
        ),
        "operational_dashboard": (
            "Use the registered rich:dashboard operation for an operational "
            "or capacity dashboard. It applies the strict native dashboard "
            "composition contract over generic Rich primitives."
        ),
        "daily_pulse_or_briefing": (
            "Use the registered rich:pulse operation instead of generic rich "
            "for this specific archetype; it is an optional preset, not a "
            "quality requirement for anything else."
        ),
    },
    "anti_patterns": [
        "widget_salad: many small unrelated card/metric/status tiles with no "
        "hierarchy or grouping, forcing the reader to scan everything equally.",
        "nested_cards: a card block containing another card block for no "
        "structural reason; prefer a single card or a section/grid of siblings.",
        "two_point_chart: a chart block with only one or two data points or a "
        "single category; use metric, status, or a sentence instead.",
        "thesis_as_status_pill: compressing a substantive claim or finding "
        "into a status/metric label instead of a paragraph or research_answer.",
        "everything_is_a_card: wrapping plain narrative prose in card/callout "
        "blocks purely to look 'rich'; use markdown/section for prose.",
        "chart_without_provenance: a chart with no source or observed_at.",
    ],
}

WRITE_DELIVERABLE_TOOL = BaseToolDefinition(
    name="write_deliverable",
    description=_WRITE_DELIVERABLE_DESCRIPTION,
    parameters={},
    provider_exposure_schema={
        "type": "object",
        "properties": {
            "content": {"type": "string", "minLength": 1},
            "format": {
                "type": "string",
                "enum": ["markdown", "plain", "html"],
                "default": "markdown",
            },
            "title": {"type": "string"},
            "outputs": {"type": "object"},
            "action": {
                "type": "string",
                "enum": ["rich", "rich:dashboard", "rich:pulse"],
            },
            "payload": {
                "type": "object",
                "description": (
                    "Inline Rich payload. Call describe_tool for the selected action's "
                    "authoritative contract."
                ),
            },
            "payload_artifact": _PAYLOAD_ARTIFACT_SCHEMA,
            "supersedes": _SUPERSEDES_SCHEMA,
            "project_id": _PROJECT_ID_SCHEMA,
            "allow_comments": {
                "type": "boolean",
                "default": False,
                "description": "Also create a public, revocable exact-revision guest-comment link. Returned as comment_url; never grants agent dispatch. A link failure preserves the deliverable and must not trigger republication.",
            },
        },
        "additionalProperties": False,
    },
    source=_SOURCE,
    category="deliverable",
    read_only=False,
    non_bypassable=True,
    descriptor_extensions={
        "presentation_contracts": {
            "rich:dashboard": DASHBOARD_PRESENTATION_DESCRIPTOR,
            "rich:pulse": PULSE_PRESENTATION_DESCRIPTOR,
        },
        "rich_media_contract": {
            "input": RICH_MEDIA_INPUT_SCHEMA,
            "persisted_reference": {"type": "object", "required": ["key"]},
            "serving": (
                "Media is authorized and validated before persistence, stored by "
                "deliverable-local key without signed URLs, and served only through "
                "authenticated or same-token deliverable media endpoints."
            ),
        },
        "composition_guide": _GENERIC_RICH_COMPOSITION_GUIDE,
        "rich_value_format": _RICH_VALUE_FORMAT_CONTRACT,
        "rich_table_layout": _RICH_TABLE_LAYOUT_CONTRACT,
        "rich_size_limits": _RICH_SIZE_LIMITS,
    },
    native_operations=[
        NativeToolOperation(
            operation="write_deliverable",
            summary="Write a Markdown, plain-text, or HTML deliverable. Only content is required.",
            mutation_kind=ToolMutationKind.CREATE,
            input_schema=_TEXT_WRITE_DELIVERABLE_SCHEMA,
            semantics=declared_default_semantics(ToolMutationKind.CREATE),
            examples=[
                {
                    "content": "## Summary\nFallback text",
                }
            ],
            side_effects=["Persists a durable deliverable after validation succeeds."],
            validator_ids=["write_deliverable.text"],
        ),
        NativeToolOperation(
            operation="rich",
            summary="Write a generic Rich Deliverable from one canonical payload source.",
            mutation_kind=ToolMutationKind.CREATE,
            input_schema=_RICH_WRITE_DELIVERABLE_SCHEMA,
            semantics=declared_default_semantics(ToolMutationKind.CREATE),
            examples=[
                {
                    "action": "rich",
                    "payload": {
                        "title": "Request trend",
                        "blocks": [
                            {
                                "type": "chart",
                                "title": "Request trend",
                                "description": "Recent request volume.",
                                "spec_version": "cognis.chart.v1",
                                "chart_type": "line",
                                "series": [
                                    {
                                        "id": "requests",
                                        "label": "Requests",
                                        "stack": "traffic",
                                        "points": [
                                            {"x": "T-1", "y": 12},
                                            {"x": "Now", "y": 18},
                                        ],
                                    }
                                ],
                                "x_axis": {"type": "category", "label": "Window"},
                                "y_axis": {
                                    "type": "linear",
                                    "label": "Requests",
                                    "unit": "req/s",
                                },
                                "stack": False,
                                "legend_position": "bottom",
                                "palette_token": "cool",
                                "source_ids": ["metrics"],
                                "source": "Metrics",
                                "source_url": "https://metrics.example.org/requests",
                                "observed_at": "2026-01-01T08:00:00+00:00",
                            }
                        ],
                        "assets": [],
                        "sources": [],
                        "datasets": [],
                        "exports": [],
                        "metadata": {},
                    },
                },
                {
                    "action": "rich",
                    "payload": {
                        "title": "Should we migrate to arm64 Bottlerocket?",
                        "blocks": [
                            {
                                "type": "research_answer",
                                "title": "Should we migrate to arm64 Bottlerocket?",
                                "answer": "Yes: it lowers node cost and matches our container images.",
                                "key_points": [
                                    "~20% lower per-node cost at equivalent throughput",
                                    "Bottlerocket's minimal OS reduces patch surface",
                                ],
                                "source_ids": ["cost-model"],
                            },
                            {
                                "type": "comparison_matrix",
                                "title": "Node option comparison",
                                "columns": [
                                    {"key": "option", "label": "Option"},
                                    {"key": "cost", "label": "Relative cost"},
                                    {"key": "ops_effort", "label": "Ops effort"},
                                ],
                                "rows": [
                                    {
                                        "option": "x86_64 Amazon Linux 2",
                                        "cost": "Baseline",
                                        "ops_effort": "Low (status quo)",
                                    },
                                    {
                                        "option": "arm64 Bottlerocket",
                                        "cost": "-20%",
                                        "ops_effort": "Medium (one-time migration)",
                                    },
                                ],
                            },
                            {
                                "type": "callout",
                                "tone": "positive",
                                "content": "Recommendation: migrate non-latency-critical workloads first.",
                            },
                        ],
                        "assets": [],
                        "sources": [{"id": "cost-model", "title": "Internal cost model"}],
                        "datasets": [],
                        "exports": [],
                        "metadata": {},
                    },
                },
            ],
            side_effects=["Persists a durable deliverable after validation succeeds."],
            validator_ids=["write_deliverable.rich"],
        ),
        NativeToolOperation(
            operation="rich:dashboard",
            summary=(
                "Author a validated native dashboard with compact metrics, "
                "structured data, and a wide presentation canvas."
            ),
            mutation_kind=ToolMutationKind.CREATE,
            input_schema=_DASHBOARD_AUTHORING_SCHEMA,
            semantics=declared_default_semantics(ToolMutationKind.CREATE),
            examples=[
                {
                    "action": "rich:dashboard",
                    "payload": {
                        key: value for key, value in DASHBOARD_SKELETON.items() if key != "metadata"
                    }
                    | {
                        "metadata": {
                            key: value
                            for key, value in DASHBOARD_SKELETON["metadata"].items()
                            if key != "presentation"
                        }
                    },
                }
            ],
            side_effects=[
                "Persists a deliverable only after the dashboard presentation validator succeeds."
            ],
            validator_ids=["write_deliverable.rich"],
        ),
        NativeToolOperation(
            operation="rich:pulse",
            summary=(
                "Author a validated, visual-first Pulse Rich Deliverable using the registered "
                "composition grammar. Use meaningful icons for every metric and renderer-safe "
                "images/visual editorial cards when they clarify a decision; describe this "
                "operation before authoring."
            ),
            mutation_kind=ToolMutationKind.CREATE,
            input_schema=_PULSE_AUTHORING_SCHEMA,
            semantics=declared_default_semantics(ToolMutationKind.CREATE),
            examples=[
                {
                    "action": "rich:pulse",
                    "payload": {
                        "title": "Daily pulse",
                        **{
                            key: value
                            for key, value in PULSE_DAILY_SKELETON.items()
                            if key != "metadata"
                        },
                        "metadata": {
                            key: value
                            for key, value in PULSE_DAILY_SKELETON["metadata"].items()
                            if key != "presentation"
                        },
                    },
                }
            ],
            side_effects=[
                "Persists a deliverable only after the Pulse presentation validator succeeds."
            ],
            validator_ids=["write_deliverable.rich"],
        ),
    ],
)

ATTACH_ARTIFACT_TOOL = ToolDefinition(
    name="attach_artifact",
    description=(
        "Queue an existing persisted Cognis artifact or deliverable for presentation with the "
        "final response of this turn. Accepts only an `art_…`, `att_…`, `doc_…`, `img_…`, or `dlv_…` content "
        "reference. "
        "Local paths, URLs, filenames, and bytes must first be published as an artifact. "
        "The same content reference cannot be attached twice in one turn."
    ),
    parameters={
        "type": "object",
        "properties": {
            "content_ref": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Persisted Cognis content reference to present: `art_…`, `att_…`, `doc_…`, or `img_…` for "
                    "an artifact, or `dlv_…` for a deliverable."
                ),
            }
        },
        "required": ["content_ref"],
        "additionalProperties": False,
    },
    source=_SOURCE,
    category="deliverable",
    read_only=False,
)

STEP_REQUEST_QUESTIONS_TOOL = ToolDefinition(
    name="step_request_questions",
    description=(
        "Request structured clarification while staying in this execution. Questions from "
        "children and tasks go to the responsible conversation agent, which can answer "
        "or forward to the user; direct-chat questions go to the user."
    ),
    parameters={
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "minItems": 1,
                "description": "Structured question set to ask the caller.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Stable question identifier."},
                        "header": {
                            "type": "string",
                            "description": "Optional short section label.",
                        },
                        "question": {"type": "string", "description": "Question text."},
                        "options": {
                            "type": "array",
                            "description": "Optional selectable answers.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "label": {"type": "string"},
                                    "description": {"type": "string"},
                                },
                                "required": ["id", "label"],
                            },
                        },
                        "multiple": {"type": "boolean", "description": "Allow multiple options."},
                        "allow_custom": {
                            "type": "boolean",
                            "description": "Allow a free-form custom answer.",
                        },
                        "required": {"type": "boolean", "description": "Require an answer."},
                    },
                    "required": ["id", "question"],
                },
            },
            "context": {
                "type": "object",
                "description": "Optional background context for the question set.",
            },
        },
        "required": ["questions"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

ANSWER_QUESTION_TOOL = ToolDefinition(
    name="answer_question",
    description=(
        "Answer a pending question assigned to this conversation, from a task or another "
        "execution. Use context and the user's preferences; if unsure, forward_question "
        "to the user rather than guess. This does not resolve approvals or auth requests."
    ),
    parameters={
        "type": "object",
        "properties": {
            "question_id": {"type": "string", "minLength": 1},
            "expected_revision": {"type": "integer", "minimum": 1},
            "answers": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "question_id": {"type": "string", "minLength": 1},
                        "selected_option_ids": {"type": "array", "items": {"type": "string"}},
                        "custom_answer": {"type": "string"},
                    },
                    "required": ["question_id"],
                },
            },
        },
        "required": ["question_id", "expected_revision", "answers"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

FORWARD_QUESTION_TOOL = ToolDefinition(
    name="forward_question",
    description=(
        "Pass a pending question assigned to this conversation to the user when their input "
        "is needed. Keeps the original questions, origin, expiry, and paused execution."
    ),
    parameters={
        "type": "object",
        "properties": {
            "question_id": {"type": "string", "minLength": 1},
            "expected_revision": {"type": "integer", "minimum": 1},
        },
        "required": ["question_id", "expected_revision"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

REQUEST_CREDENTIAL_TOOL = ToolDefinition(
    name="request_credential",
    description=(
        "Request a durable credential from the user without exposing its secret value to the "
        "LLM. This call suspends the current turn until the user approves, denies, cancels, or "
        "the request times out. On approval, the credential is stored and granted to the current "
        "agent before this call returns. Resume the original operation using the returned "
        "credential ID; do not ask the user for the same credential again."
    ),
    parameters={
        "type": "object",
        "properties": {
            "credential_id": {"type": "string", "description": "Credential ID to create/update"},
            "kind": {
                "type": "string",
                "enum": list(SUPPORTED_CREDENTIAL_KINDS),
                "description": ("Credential kind. Use 'username_password' for login credentials."),
            },
            "label": {"type": "string", "description": "Human-readable credential label"},
            "description": {"type": "string", "description": "Why this credential is needed"},
            "metadata": {
                "type": "object",
                "description": "Non-secret metadata such as login_url or domain",
            },
            "required_fields": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Expected payload fields such as username/password/token",
            },
            "agent_id": {"type": "string", "description": "Optional agent scope override"},
            "scope": {"type": "string", "description": "Credential scope (default: user)"},
        },
        "required": ["credential_id", "kind", "label"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

REQUEST_AUTH_CHALLENGE_TOOL = ToolDefinition(
    name="request_auth_challenge",
    description=(
        "Request a live auth or MFA challenge response from the user without exposing the value to the LLM."
    ),
    parameters={
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "description": "Challenge kind such as otp_code or push_approval",
            },
            "label": {"type": "string", "description": "Short title shown to the user"},
            "message": {"type": "string", "description": "What the user should do"},
            "metadata": {
                "type": "object",
                "description": "Safe non-secret context such as origin/domain/login_url",
            },
            "required_fields": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Expected response fields, e.g. code",
            },
            "timeout_seconds": {"type": "integer", "description": "Challenge timeout in seconds"},
        },
        "required": ["kind", "label", "message"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

LIST_CREDENTIALS_TOOL = ToolDefinition(
    name="list_credentials",
    description=(
        "List credential metadata that the current agent is allowed to use. "
        "Use this to discover available credential IDs before requesting or using one."
    ),
    parameters={
        "type": "object",
        "properties": {
            "kind": {"type": "string", "description": "Optional credential kind filter"},
            "domain": {"type": "string", "description": "Optional domain filter"},
            "origin": {"type": "string", "description": "Optional origin filter"},
            "label_contains": {
                "type": "string",
                "description": "Optional case-insensitive label filter",
            },
        },
    },
    source=_SOURCE,
    category="workflow",
    read_only=True,
)

STEP_TODO_WRITE_TOOL = ToolDefinition(
    name="step_todo_write",
    description=(
        "Track progress for genuine multistep work. Keep statuses current as work changes, "
        "and complete or cancel every item before finishing. The todos array replaces the "
        "entire current list."
    ),
    parameters={
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "Brief description of the task.",
                        },
                        "status": {
                            "type": "string",
                            "enum": ["pending", "in_progress", "completed", "cancelled"],
                            "description": "Current status of the task.",
                        },
                    },
                    "required": ["content", "status"],
                },
                "description": "The updated todo list.",
            },
        },
        "required": ["todos"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

STEP_TODO_LIST_TOOL = ToolDefinition(
    name="step_todo_list",
    description="Read the durable todo list for the current step.",
    parameters={"type": "object", "properties": {}},
    source=_SOURCE,
    category="workflow",
    read_only=True,
)


# Stage 36: switch_executor — controller-handled tool that changes the
# conversation's active executor for subsequent executor-routed tool calls.
# The active executor binding persists across turns and steps until the
# next switch (by the agent or by the user via /executor). The controller
# never auto-changes it; this tool is the agent's only mutator.
SWITCH_EXECUTOR_TOOL = ToolDefinition(
    name="switch_executor",
    description=(
        "Change the active executor for subsequent tool calls in this conversation. "
        "Use when you want to keep working on a different assigned executor without "
        "specifying target_executor on every call. The target executor must be one "
        "of the executors assigned to you (primary or additional) and currently "
        "usable. Use primary executors for normal work. Additional executors are "
        "special-purpose targets and must not be used merely as fallback capacity "
        "when a primary executor is down; switch to one only when the task requires "
        "that specific machine or the user asks for it. Switch back to a primary "
        "executor after that specific work is done, and before unrelated or generic "
        "follow-up work. Switching to a non-primary (additional) executor will be "
        "flagged in your context until you switch back to a primary."
    ),
    parameters={
        "type": "object",
        "properties": {
            "executor_id": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Assigned executor id to make active. Must be one of the agent's "
                    "primary or additional executors. Additional executors are "
                    "special-purpose targets, not general fallback capacity."
                ),
            },
            "reason": {
                "type": "string",
                "description": "Brief, optional reason for the switch.",
            },
        },
        "required": ["executor_id"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

SWITCH_AGENT_PROFILE_TOOL = ToolDefinition(
    name="switch_agent_profile",
    description=(
        "Switch to another runtime profile explicitly listed as agent-switch-eligible in the "
        "current system context. Use this to match the remaining task's complexity, risk, and "
        "cost needs. Call this tool alone. The current LLM cycle ends after a successful switch "
        "and the same logical turn continues under the selected profile."
    ),
    parameters={
        "type": "object",
        "properties": {
            "profile_id": {
                "type": "string",
                "minLength": 1,
                "pattern": "\\S",
                "description": "Switch-eligible runtime profile ID.",
            },
            "reason": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "pattern": "\\S",
                "description": (
                    "Concise operational reason why the remaining task needs this profile. "
                    "State decision drivers, not private chain-of-thought."
                ),
            },
        },
        "required": ["profile_id", "reason"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)


LOOP_NEXT_MIN_DELAY_SECONDS = 60
LOOP_NEXT_MAX_DELAY_SECONDS = 3600
_LOOP_NEXT_DESCRIPTION = (
    "Schedule the next iteration of the self-paced loop that started this turn. Pick a "
    "short delay while something is changing (CI running, a review in progress) and a "
    "longer one when nothing happens. Call it once before you finish; an iteration that "
    "calls neither loop_next nor loop_stop ends the loop."
)

LOOP_NEXT_TOOL = ToolDefinition(
    name="loop_next",
    description=_LOOP_NEXT_DESCRIPTION,
    parameters={
        "type": "object",
        "properties": {
            "delay_seconds": {
                "type": "integer",
                "minimum": LOOP_NEXT_MIN_DELAY_SECONDS,
                "maximum": LOOP_NEXT_MAX_DELAY_SECONDS,
                "description": "Seconds after this iteration ends before the next one starts.",
            },
            "reason": {
                "type": "string",
                "minLength": 1,
                "maxLength": 240,
                "description": "Short reason for the chosen delay, shown in the loop status.",
            },
            "notify": {
                "type": "boolean",
                "description": (
                    "Present the next iteration's result as a separate update for the user. "
                    "Default false: the next iteration may stay quiet when nothing changed."
                ),
            },
        },
        "required": ["delay_seconds", "reason"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)

LOOP_STOP_TOOL = ToolDefinition(
    name="loop_stop",
    description=(
        "Stop the loop that started this turn because its work is done or cannot continue. "
        "No further iterations start; this turn finishes normally."
    ),
    parameters={
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "minLength": 1,
                "maxLength": 240,
                "description": "Short reason for stopping, shown to the user.",
            },
        },
        "required": ["reason"],
    },
    source=_SOURCE,
    category="workflow",
    read_only=False,
)


def loop_next_description(cache_ttl_seconds: int) -> str:
    """Return the loop_next description with the conversation's effective cache lifetime."""
    minutes = max(1, cache_ttl_seconds // 60)
    return (
        f"{_LOOP_NEXT_DESCRIPTION} The prompt cache of this conversation lasts {minutes} min: "
        f"a delay just above {minutes} min costs a full prompt rewrite, so prefer "
        f"{max(1, minutes - 1)} min or less, or a much longer wait."
    )


def workflow_tools() -> list[BaseToolDefinition]:
    """Return built-in workflow tool definitions.

    These are display-only definitions for the tool registry.
    Actual handling is done by the agent loop, not the tool router.
    """
    return [
        WRITE_DELIVERABLE_TOOL,
        ATTACH_ARTIFACT_TOOL,
        STEP_COMPLETE_TOOL,
        STEP_REQUEST_QUESTIONS_TOOL,
        ANSWER_QUESTION_TOOL,
        FORWARD_QUESTION_TOOL,
        REQUEST_CREDENTIAL_TOOL,
        REQUEST_AUTH_CHALLENGE_TOOL,
        LIST_CREDENTIALS_TOOL,
        STEP_TODO_WRITE_TOOL,
        STEP_TODO_LIST_TOOL,
        SWITCH_EXECUTOR_TOOL,
        SWITCH_AGENT_PROFILE_TOOL,
        LOOP_NEXT_TOOL,
        LOOP_STOP_TOOL,
    ]
