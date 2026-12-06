"""Domain models for tool execution and guardrails decisions."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
from pydantic_core import PydanticCustomError

from cognis import json_codec as json
from cognis.models.local_models import OllamaRuntimeCapability


class Permission(StrEnum):
    """Tool permission decision."""

    ALLOW = "allow"
    EVALUATE = "evaluate"
    DENY = "deny"


class ToolCapability(StrEnum):
    """Capability labels used by step profiles and tool classification."""

    READ = "read"
    WRITE = "write"
    PRIVILEGED = "privileged"
    DESTRUCTIVE = "destructive"


NATIVE_TOOL_SOURCE_TYPES = frozenset({"builtin", "controller", "executor"})

# Native categories are declarations, not text-classifier hints. New categories
# must be mapped here or declare a profile_group at their owning definition.
NATIVE_CATEGORY_PROFILE_GROUPS: dict[str, str] = {
    "filesystem": "filesystem",
    "lsp": "filesystem",
    "shell": "shell",
    "web": "web",
    "browser": "browser",
    "memory": "memory",
    "conversations": "conversations",
    "office": "office",
    "development": "development",
    "personal": "personal",
    "communication": "communication",
    # Preserve existing profile routing for these legacy category labels.
    "channels": "development",
    "document": "development",
    "image": "development",
    "knowledgebase": "development",
    "projects": "development",
    "task_continuation": "development",
    **dict.fromkeys(
        (
            "system",
            "context",
            "workflow",
            "orchestration",
            "deliverable",
            "schedule",
            "artifact",
            "datetime",
            "skill",
            "mcp",
            "general",
        ),
        "system",
    ),
    "agent_management": "development",
    "mcp_management": "development",
}


class ToolSource(BaseModel):
    """Origin metadata for a tool definition."""

    type: str
    server_name: str | None = None
    server_id: str | None = None
    raw_tool_name: str | None = None
    skill_id: str | None = None
    skill_version_id: str | None = None
    skill_content_hash: str | None = None


class ToolMutationKind(StrEnum):
    """Stable operation mutation classification used by introspection."""

    READ = "read"
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    EXECUTE = "execute"


class ToolValueSemantics(BaseModel):
    """Behavior not expressible precisely in portable JSON Schema."""

    omitted: str
    null: str
    arrays: str
    concurrency: str


class ToolDynamicOption(BaseModel):
    """A runtime-populated or schema-declared option set."""

    path: str
    source: str
    values: list[Any] = Field(default_factory=list)
    authoritative: bool = True


class NativeToolOperation(BaseModel):
    """Declared authoritative contract for one native tool operation."""

    operation: str
    summary: str
    mutation_kind: ToolMutationKind
    input_schema: dict[str, Any]
    semantics: ToolValueSemantics
    dynamic_options: list[ToolDynamicOption] = Field(default_factory=list)
    examples: list[dict[str, Any]] = Field(default_factory=list)
    side_effects: list[str] = Field(default_factory=list)
    validator_ids: list[str] = Field(default_factory=list)


# Public descriptor payloads intentionally use the same shape as native declarations.
ToolOperationDescriptor = NativeToolOperation


class ToolDescriptor(BaseModel):
    """Versioned, hash-addressed contract used for exposure and validation."""

    schema_version: str = "cognis.tool.v2"
    schema_hash: str = ""
    authority: Literal["native", "external"] = "native"
    input_schema: dict[str, Any]
    operations: list[NativeToolOperation]
    annotations: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] | None = None
    extensions: dict[str, Any] = Field(default_factory=dict)


class ToolDefinition(BaseModel):
    """Tool metadata exposed to the LLM and executor."""

    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    provider_exposure_schema: dict[str, Any] | None = None
    provider_exposure_waiver: str | None = None
    source: ToolSource
    category: str = "general"
    profile_group: str | None = None
    read_only: bool = False
    capabilities: list[ToolCapability] = Field(default_factory=list)
    classification_status: str | None = None
    classification_source: str | None = None
    classification_confidence: float | None = None
    requires_secrets: list[str] = Field(default_factory=list)
    timeout_seconds: int = 30
    non_bypassable: bool = False
    max_result_size: int = 50_000
    # Every tool result is external data unless a definition explicitly opts
    # out; the router frames untrusted results for the model.
    content_trust: Literal["trusted", "untrusted"] = "untrusted"
    risk_level: str | None = None
    aliases: list[dict[str, Any]] = Field(default_factory=list)
    canonical_name: str | None = None
    primary_name: str | None = None
    configurable: bool = True
    surfaces: dict[str, str] = Field(default_factory=dict)
    descriptor: ToolDescriptor | None = None
    annotations: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] | None = None
    descriptor_extensions: dict[str, Any] = Field(default_factory=dict)
    native_operations: list[NativeToolOperation] | None = None
    # Runtime-only metadata for executable skill tools (recipe, assets, etc.)
    # Not sent to the LLM — used by executor handlers for execution.
    execution_metadata: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _build_authoritative_descriptor(self) -> ToolDefinition:
        """Ensure every tool has one schema authority before registry entry."""

        authority: Literal["native", "external"] = (
            "native" if self.source.type in {"builtin", "controller", "executor"} else "external"
        )
        if authority == "native":
            if not self.native_operations:
                raise ValueError(f"native tool {self.name!r} must declare native_operations")
            if self.read_only and any(
                operation.mutation_kind is not ToolMutationKind.READ
                for operation in self.native_operations
            ):
                raise ValueError(
                    f"read-only native tool {self.name!r} declares a mutating operation"
                )
            if not self.read_only and all(
                operation.mutation_kind is ToolMutationKind.READ
                for operation in self.native_operations
            ):
                raise ValueError(
                    f"native tool {self.name!r} contains only reads but read_only is false"
                )
            schema = derive_native_input_schema(self.native_operations)
            self.descriptor = finalize_tool_descriptor(
                ToolDescriptor(
                    authority="native",
                    input_schema=schema,
                    operations=self.native_operations,
                    annotations=self.annotations,
                    output_schema=self.output_schema,
                    extensions=self.descriptor_extensions,
                )
            )
        else:
            self.native_operations = None
            self.descriptor = build_external_tool_descriptor(
                name=self.name,
                description=self.description,
                parameters=self.parameters,
                annotations=self.annotations,
                output_schema=self.output_schema,
                extensions=self.descriptor_extensions,
            )
        # ``parameters`` remains on the wire for compatibility with executor RPC,
        # but the versioned descriptor is authoritative and cannot diverge.
        self.parameters = self.descriptor.input_schema
        self.annotations = self.descriptor.annotations
        self.output_schema = self.descriptor.output_schema
        return self

    @model_validator(mode="after")
    def _declare_native_classification(self) -> ToolDefinition:
        """Normalize native metadata from structured declarations only."""

        if self.source.type not in NATIVE_TOOL_SOURCE_TYPES:
            return self
        self.profile_group = self.profile_group or NATIVE_CATEGORY_PROFILE_GROUPS.get(self.category)
        if not self.capabilities:
            self.capabilities = [ToolCapability.READ if self.read_only else ToolCapability.WRITE]
        if (
            any(
                operation.mutation_kind is ToolMutationKind.DELETE
                for operation in (self.native_operations or [])
            )
            and ToolCapability.DESTRUCTIVE not in self.capabilities
        ):
            self.capabilities.append(ToolCapability.DESTRUCTIVE)
        if self.read_only and set(self.capabilities) != {ToolCapability.READ}:
            raise ValueError(f"read-only native tool {self.name!r} declares mutating capabilities")
        if not self.read_only and not (
            set(self.capabilities)
            & {ToolCapability.WRITE, ToolCapability.PRIVILEGED, ToolCapability.DESTRUCTIVE}
        ):
            raise ValueError(f"mutating native tool {self.name!r} declares only read capabilities")
        self.classification_status = "ready"
        self.classification_source = "declared"
        self.classification_confidence = 1.0
        return self


class NativeToolDefinition(ToolDefinition):
    """Concise declaration for a native tool with one explicit operation."""

    mutation_kind: ToolMutationKind | None = None
    semantics: ToolValueSemantics | None = None
    dynamic_options: list[ToolDynamicOption] = Field(default_factory=list)
    examples: list[dict[str, Any]] = Field(default_factory=list)
    side_effects: list[str] = Field(default_factory=list)
    validator_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _declare_single_operation(cls, value: Any) -> Any:
        if not isinstance(value, dict) or value.get("native_operations"):
            return value
        payload = dict(value)
        read_only = bool(payload.get("read_only", False))
        mutation_kind = payload.get("mutation_kind")
        if mutation_kind is None:
            mutation_kind = ToolMutationKind.READ if read_only else ToolMutationKind.EXECUTE
        schema = json.loads(
            json.dumps(payload.get("parameters") or {"type": "object", "properties": {}})
        )
        semantics = payload.get("semantics") or declared_default_semantics(
            ToolMutationKind(mutation_kind)
        )
        examples = payload.get("examples") or [_minimal_schema_example(schema)]
        payload["native_operations"] = [
            NativeToolOperation(
                operation=str(payload.get("name", "")),
                summary=str(payload.get("description", "")).strip().split(".", 1)[0],
                mutation_kind=ToolMutationKind(mutation_kind),
                input_schema=schema,
                semantics=semantics,
                dynamic_options=list(payload.get("dynamic_options") or []),
                examples=examples,
                side_effects=list(payload.get("side_effects") or []),
                validator_ids=list(payload.get("validator_ids") or []),
            )
        ]
        return payload


def declared_default_semantics(mutation_kind: ToolMutationKind) -> ToolValueSemantics:
    """Defaults derived only from an explicitly declared mutation kind."""

    return ToolValueSemantics(
        omitted="use the operation default or leave the value absent",
        null="accepted only where the operation schema explicitly permits null",
        arrays="replace the array unless this operation explicitly declares add/remove semantics",
        concurrency=(
            "may run concurrently with other reads"
            if mutation_kind is ToolMutationKind.READ
            else "may conflict with concurrent mutations; use current resource state"
        ),
    )


def derive_native_input_schema(operations: list[NativeToolOperation]) -> dict[str, Any]:
    """Derive the sole model/runtime schema from declared native operations."""

    if not operations:
        raise ValueError("native tool must declare at least one operation")
    names = [operation.operation for operation in operations]
    if len(set(names)) != len(names):
        raise ValueError("native operation names must be unique")
    schemas = [json.loads(json.dumps(operation.input_schema)) for operation in operations]
    if len(schemas) == 1:
        return dict(schemas[0])
    default_operations = [
        name
        for name, schema in zip(names, schemas, strict=True)
        if "action" not in (schema.get("properties") or {})
    ]
    if len(default_operations) > 1:
        raise ValueError("native tool can declare at most one actionless default operation")
    for name, schema in zip(names, schemas, strict=True):
        action = (schema.get("properties") or {}).get("action")
        if name in default_operations:
            continue
        if not isinstance(action, dict) or action.get("const") != name:
            raise ValueError(
                f"native operation {name!r} must declare properties.action.const={name!r}"
            )
        required = schema.get("required")
        if not isinstance(required, list) or "action" not in required:
            raise ValueError(f"native operation {name!r} must require action")
    definitions: dict[str, Any] = {}
    for schema in schemas:
        raw_definitions = schema.get("definitions")
        if not isinstance(raw_definitions, dict):
            continue
        for definition_name, definition in raw_definitions.items():
            existing = definitions.get(definition_name)
            if existing is not None and existing != definition:
                raise ValueError(
                    f"native operations declare conflicting schema definition {definition_name!r}"
                )
            definitions[definition_name] = definition
    derived: dict[str, Any] = {"oneOf": schemas}
    if definitions:
        derived["definitions"] = definitions
    return derived


def tool_input_schema(tool: ToolDefinition) -> dict[str, Any]:
    """Return the authoritative schema used for descriptors and validation."""

    assert tool.descriptor is not None
    return tool.descriptor.input_schema


def tool_provider_exposure_schema(tool: ToolDefinition) -> dict[str, Any]:
    """Return an explicitly declared provider schema or the authoritative schema."""

    return tool.provider_exposure_schema or tool_input_schema(tool)


def tool_with_input_schema(
    tool: ToolDefinition,
    schema: dict[str, Any],
    *,
    name: str | None = None,
    description: str | None = None,
    dynamic_options: list[ToolDynamicOption] | None = None,
    extensions: dict[str, Any] | None = None,
) -> ToolDefinition:
    """Return a revalidated tool copy after runtime schema enrichment."""

    payload = tool.model_dump(mode="python")
    payload["parameters"] = schema
    payload["descriptor"] = None
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description
    if tool.native_operations:
        operation_schemas = schema.get("oneOf") if len(tool.native_operations) > 1 else [schema]
        if not isinstance(operation_schemas, list) or len(operation_schemas) != len(
            tool.native_operations
        ):
            raise ValueError("runtime schema overlay does not match native operation count")
        payload["native_operations"] = [
            operation.model_copy(update={"input_schema": operation_schema})
            for operation, operation_schema in zip(
                tool.native_operations, operation_schemas, strict=True
            )
            if isinstance(operation_schema, dict)
        ]
    enriched = ToolDefinition.model_validate(payload)
    if dynamic_options is None and extensions is None:
        return enriched
    operations = [
        operation.model_copy(
            update={
                "dynamic_options": [
                    *operation.dynamic_options,
                    *(dynamic_options or []),
                ]
            }
        )
        for operation in enriched.native_operations or []
    ]
    if operations:
        enriched_payload = enriched.model_dump(mode="python")
        enriched_payload["descriptor"] = None
        enriched_payload["native_operations"] = operations
        enriched_payload["descriptor_extensions"] = {
            **enriched.descriptor_extensions,
            **(extensions or {}),
        }
        return ToolDefinition.model_validate(enriched_payload)
    assert enriched.descriptor is not None
    descriptor = finalize_tool_descriptor(
        enriched.descriptor.model_copy(
            update={
                "operations": [
                    operation.model_copy(
                        update={
                            "dynamic_options": [
                                *operation.dynamic_options,
                                *(dynamic_options or []),
                            ]
                        }
                    )
                    for operation in enriched.descriptor.operations
                ],
                "extensions": {
                    **enriched.descriptor.extensions,
                    **(extensions or {}),
                },
            }
        )
    )
    return enriched.model_copy(update={"descriptor": descriptor})


def finalize_tool_descriptor(descriptor: ToolDescriptor) -> ToolDescriptor:
    """Return a descriptor with a deterministic hash over its public contract."""

    payload = descriptor.model_dump(mode="json", exclude={"schema_hash"})
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    return descriptor.model_copy(update={"schema_hash": f"sha256:{digest}"})


def build_external_tool_descriptor(
    *,
    name: str,
    description: str,
    parameters: dict[str, Any],
    annotations: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
    extensions: dict[str, Any] | None = None,
) -> ToolDescriptor:
    """Build an advisory baseline descriptor from an external live schema."""

    schema = json.loads(json.dumps(parameters or {"type": "object", "properties": {}}))
    operation = NativeToolOperation(
        operation=name,
        summary=description.strip().split(".", 1)[0] or name,
        mutation_kind=ToolMutationKind.EXECUTE,
        input_schema=schema,
        semantics=declared_default_semantics(ToolMutationKind.EXECUTE),
        dynamic_options=_enum_options(schema),
        examples=[_minimal_schema_example(schema)],
        side_effects=["External annotations are advisory; execution policy is enforced by Cognis."],
    )
    return finalize_tool_descriptor(
        ToolDescriptor(
            authority="external",
            input_schema=schema,
            operations=[operation],
            annotations=dict(annotations or {}),
            output_schema=output_schema,
            extensions=dict(extensions or {}),
        )
    )


def _enum_options(schema: dict[str, Any]) -> list[ToolDynamicOption]:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return []
    # Sorted: the schema hash covers this list, and canonical JSON transports
    # (the HA controller bridge) reorder property keys.
    return [
        ToolDynamicOption(path=f"$.{name}", source="schema.enum", values=list(field["enum"]))
        for name, field in sorted(properties.items())
        if isinstance(field, dict) and isinstance(field.get("enum"), list)
    ]


def _minimal_schema_example(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    required = schema.get("required")
    required_names = required if isinstance(required, list) else []
    example = {
        str(name): _example_value(properties[name])
        for name in required_names
        if isinstance(properties.get(name), dict)
    }
    example.update(
        {
            str(name): field["const"]
            for name, field in properties.items()
            if isinstance(field, dict) and "const" in field
        }
    )
    return example


def _example_value(schema: dict[str, Any]) -> Any:
    if "const" in schema:
        return schema["const"]
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        schema_type = next((item for item in schema_type if item != "null"), "null")
    if schema_type == "string":
        return "value"
    if schema_type in {"integer", "number"}:
        return schema.get("minimum", 0)
    if schema_type == "boolean":
        return False
    if schema_type == "array":
        minimum = schema.get("minItems", 0)
        item_schema = schema.get("items")
        if isinstance(minimum, int) and minimum > 0 and isinstance(item_schema, dict):
            return [_example_value(item_schema) for _ in range(minimum)]
        return []
    if schema_type == "object":
        return _minimal_schema_example(schema)
    return None


def tool_capabilities(tool: ToolDefinition) -> set[ToolCapability]:
    """Return the normalized capability set for a tool."""

    if tool.capabilities:
        return {ToolCapability(capability) for capability in tool.capabilities}
    return {ToolCapability.READ} if tool.read_only else {ToolCapability.WRITE}


AUTO_PROFILE_GROUPS: tuple[str, ...] = (
    "filesystem",
    "shell",
    "web",
    "browser",
    "development",
    "office",
    "personal",
    "communication",
    "conversations",
)

RESERVED_PROFILE_GROUPS: tuple[str, ...] = ("memory", "system")

ALL_PROFILE_GROUPS: tuple[str, ...] = (*AUTO_PROFILE_GROUPS, *RESERVED_PROFILE_GROUPS)


def native_tool_classification_error(tool: ToolDefinition) -> str | None:
    """Validate native declarations at registration and inventory boundaries."""

    if tool.source.type not in NATIVE_TOOL_SOURCE_TYPES:
        return None
    if not (
        tool.profile_group in ALL_PROFILE_GROUPS
        and tool.capabilities
        and tool.classification_source == "declared"
        and tool.classification_status == "ready"
        and tool.classification_confidence == 1.0
    ):
        return "missing or invalid declared native classification"
    capabilities = set(tool.capabilities)
    if tool.read_only != (capabilities == {ToolCapability.READ}):
        return "native classification conflicts with read_only"
    return None


def tool_profile_group(tool: ToolDefinition) -> str:
    """Return the effective profile group for a tool."""

    if tool.profile_group:
        return tool.profile_group
    return NATIVE_CATEGORY_PROFILE_GROUPS.get(tool.category, "development")


def stable_tool_id(tool: ToolDefinition) -> str:
    """Return a stable identifier for a tool definition."""
    if tool.source.type in {"local_mcp", "intaris_mcp"}:
        server_id = tool.source.server_id or tool.source.server_name or "unknown"
        raw_name = tool.source.raw_tool_name or tool.name
        return f"mcp:{server_id}:{raw_name}"
    if tool.source.type == "skill":
        skill_id = tool.source.skill_id or "unknown"
        raw_name = tool.source.raw_tool_name or tool.name
        return f"skill:{skill_id}:{raw_name}"
    if tool.source.type == "controller":
        return f"controller:{tool.name}"
    return f"builtin:{tool.name}"


def tool_display_name(tool: ToolDefinition) -> str:
    """Return the user-authored display name for a tool when available."""

    if tool.source.type == "skill" and tool.source.raw_tool_name:
        return tool.source.raw_tool_name
    return tool.name


def tool_matches_identifier(tool: ToolDefinition, identifier: str) -> bool:
    """Return whether an identifier matches a tool's stable, internal, or legacy name."""

    return bool(
        identifier
        and (
            tool.name == identifier
            or stable_tool_id(tool) == identifier
            or (
                tool.source.type == "skill"
                and tool.source.raw_tool_name is not None
                and tool.source.raw_tool_name == identifier
            )
        )
    )


_SAFE_TOOL_NAME_PATTERN = re.compile(r"[^a-zA-Z0-9_-]+")
_MAX_TOOL_NAME_LENGTH = 64


def sanitize_mcp_tool_name(server_name: str, raw_tool_name: str) -> str:
    """Return a provider-safe MCP tool name.

    The base shape follows the spec (`mcp_<server>__<tool>`). Simple segment
    normalization does not add a suffix by itself; callers that discover an
    actual normalized-name collision should request a suffixed variant.
    """

    safe_server = _sanitize_tool_segment(server_name)
    safe_tool = _sanitize_tool_segment(raw_tool_name)
    base_name = f"mcp_{safe_server}__{safe_tool}"
    if len(base_name) <= _MAX_TOOL_NAME_LENGTH:
        return base_name
    return sanitize_mcp_tool_name_with_suffix(server_name, raw_tool_name)


def sanitize_mcp_tool_name_with_suffix(server_name: str, raw_tool_name: str) -> str:
    """Return a provider-safe MCP tool name with a stable disambiguating suffix."""

    safe_server = _sanitize_tool_segment(server_name)
    safe_tool = _sanitize_tool_segment(raw_tool_name)
    base_name = f"mcp_{safe_server}__{safe_tool}"
    suffix = hashlib.sha1(f"{server_name}:{raw_tool_name}".encode()).hexdigest()[:8]
    trimmed = base_name[: _MAX_TOOL_NAME_LENGTH - len(suffix) - 1].rstrip("_")
    return f"{trimmed}_{suffix}"


def _sanitize_tool_segment(value: str) -> str:
    cleaned = _SAFE_TOOL_NAME_PATTERN.sub("_", value).strip("_")
    return cleaned or "tool"


def executor_retry_call_id(call_id: str, attempt: int = 0) -> str:
    """Derive a stable receipt identity for a controller-authorized replay."""
    if type(attempt) is not int or attempt < 0:
        raise ValueError("Invalid executor retry attempt")
    if attempt == 0:
        return call_id
    return f"retry_{hashlib.sha256(f'{call_id}:{attempt}'.encode()).hexdigest()}"


class ToolCall(BaseModel):
    """Normalized tool call request."""

    call_id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    execution_scope_id: str | None = None
    runtime_metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def executor_call_id(self) -> str:
        """Keep replay receipts distinct without changing the canonical call identity."""
        attempt = self.runtime_metadata.get("executor_retry_attempt", 0)
        if self.name != "bash":
            return self.call_id
        return executor_retry_call_id(self.call_id, attempt)


class MCPOAuth2Config(BaseModel):
    """OAuth 2.1 configuration for HTTP MCP servers."""

    type: Literal["oauth2"] = "oauth2"
    issuer: str | None = None
    authorization_server: str | None = None
    resource: str | None = None
    scopes: list[str] = Field(default_factory=list)
    client_id: str | None = None
    client_secret_ref: str | None = None
    redirect_uri: str | None = None
    flow: Literal["auto", "authorization_code", "device_code"] = "auto"
    callback_mode: Literal["auto", "controller_public", "executor_loopback", "loopback_manual"] = (
        "auto"
    )
    oauth_executor_id: str | None = None
    dynamic_client_registration: bool = False
    client_metadata_document_url: str | None = None
    authorization_params: dict[str, str] = Field(default_factory=dict)


class MCPAuthConfig(BaseModel):
    """MCP auth mode configuration."""

    type: Literal["none", "static_headers", "oauth2", "credential_bearer"] = "none"
    credential_ref: str | None = Field(
        default=None, pattern=r"^\$credential:[A-Za-z0-9_-]+\.token$"
    )
    credential_agent_id: str | None = Field(default=None, min_length=1)
    issuer: str | None = None
    authorization_server: str | None = None
    resource: str | None = None
    scopes: list[str] = Field(default_factory=list)
    client_id: str | None = None
    client_secret_ref: str | None = None
    redirect_uri: str | None = None
    flow: Literal["auto", "authorization_code", "device_code"] = "auto"
    callback_mode: Literal["auto", "controller_public", "executor_loopback", "loopback_manual"] = (
        "auto"
    )
    oauth_executor_id: str | None = None
    dynamic_client_registration: bool = False
    client_metadata_document_url: str | None = None
    authorization_params: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_credential_binding(self) -> MCPAuthConfig:
        if self.type == "credential_bearer":
            if not self.credential_ref or not self.credential_agent_id:
                raise ValueError(
                    "Credential bearer auth requires credential_ref and credential_agent_id"
                )
        elif self.credential_ref is not None or self.credential_agent_id is not None:
            raise ValueError("Credential binding fields require credential_bearer auth")
        return self


def effective_mcp_auth_config(
    auth_config: dict[str, Any] | MCPAuthConfig | None,
    headers: dict[str, str] | None = None,
) -> MCPAuthConfig:
    """Return explicit auth config or legacy static-header compatibility mode."""

    if isinstance(auth_config, MCPAuthConfig):
        return auth_config
    if isinstance(auth_config, dict) and auth_config:
        return MCPAuthConfig.model_validate(auth_config)
    return MCPAuthConfig(type="static_headers" if headers else "none")


def mcp_headers_have_authorization(headers: dict[str, str] | None) -> bool:
    return any(str(key).lower() == "authorization" for key in (headers or {}))


_RESERVED_OAUTH_AUTHORIZATION_PARAMS = {
    "client_id",
    "code_challenge",
    "code_challenge_method",
    "redirect_uri",
    "response_type",
    "state",
}


class MCPServerConfig(BaseModel):
    """Configuration for a local MCP server."""

    server_id: str | None = None
    name: str
    transport: str = "stdio"
    command: str | None = None  # Required for stdio transport
    url: str | None = None  # Required for sse/streamable_http transport
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    auth_config: MCPAuthConfig | None = Field(default_factory=MCPAuthConfig)
    timeout_seconds: int = 30
    connect_timeout_seconds: int = 15

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> MCPServerConfig:
        self.auth_config = effective_mcp_auth_config(self.auth_config, self.headers)
        if self.transport == "stdio":
            if not self.command:
                raise PydanticCustomError(
                    "mcp_stdio_command_required",
                    "command is required for stdio transport",
                )
            if self.headers:
                raise PydanticCustomError(
                    "mcp_stdio_headers_forbidden",
                    "headers are not allowed for stdio transport",
                )
            if self.auth_config.type == "oauth2":
                raise PydanticCustomError(
                    "mcp_oauth_http_transport_required",
                    "OAuth is only supported for HTTP MCP transports",
                )
            if self.auth_config.type == "credential_bearer":
                raise ValueError("Credential bearer auth requires an HTTP MCP transport")
            self.url = None
        elif self.transport in ("sse", "streamable_http"):
            if not self.url:
                raise PydanticCustomError(
                    "mcp_url_required",
                    f"url is required for {self.transport} transport",
                )
            if self.env:
                raise PydanticCustomError(
                    "mcp_http_env_forbidden",
                    f"env is not allowed for {self.transport} transport; use headers",
                )
            self.command = None
            self.args = []
        else:
            raise PydanticCustomError(
                "mcp_transport_invalid",
                f"unsupported MCP transport: {self.transport}",
            )
        if self.auth_config.type == "oauth2" and mcp_headers_have_authorization(self.headers):
            raise PydanticCustomError(
                "mcp_oauth_authorization_header_forbidden",
                "Authorization headers are not allowed when OAuth is enabled",
            )
        if self.auth_config.type == "credential_bearer":
            from urllib.parse import urlsplit

            parsed = urlsplit(self.url or "")
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise ValueError("Credential bearer auth requires an HTTPS URL without userinfo")
            if mcp_headers_have_authorization(self.headers):
                raise ValueError(
                    "Authorization headers are not allowed with credential bearer auth"
                )
        if self.auth_config.type == "oauth2":
            forbidden_params = _RESERVED_OAUTH_AUTHORIZATION_PARAMS.intersection(
                {str(key).lower() for key in self.auth_config.authorization_params}
            )
            if forbidden_params:
                raise PydanticCustomError(
                    "mcp_oauth_reserved_authorization_param",
                    "authorization_params cannot override reserved OAuth parameters",
                )
        if self.auth_config.type != "oauth2" and self.auth_config.dynamic_client_registration:
            raise PydanticCustomError(
                "mcp_dynamic_client_registration_requires_oauth",
                "dynamic client registration is only valid for OAuth MCP auth",
            )
        return self


# Key used in executor config JSON for MCP server ID references.
MCP_SERVER_IDS_KEY = "mcp_server_ids"
MCP_CREDENTIAL_BINDING_PROTOCOL = "credential-bearer-v1"
# Executors that answer ``shell.background_stop`` advertise this at executor.ready.
BACKGROUND_SHELL_STOP_PROTOCOL = "shell-background-stop-v1"


class ExecutorCapabilities(BaseModel):
    """Capabilities advertised by an executor."""

    binary_transfers: bool = False
    durable_tool_receipts: bool = False
    mcp_credential_bindings: bool = False
    # Accepts complete nested program results (32 MiB per run) instead of the
    # model-facing previews; negotiated with ``PROGRAM_FULL_RESULTS_PROTOCOL``.
    program_full_results: bool = False
    # Runs skill program tools with dependencies, helper modules and credentials;
    # negotiated with ``PROGRAM_ENVIRONMENTS_PROTOCOL``.
    program_environments: bool = False
    # Owner stop of background shells; negotiated with ``BACKGROUND_SHELL_STOP_PROTOCOL``.
    background_shell_stop: bool = False
    # Returns timed segments, accepts measured audio duration and reports
    # non-delivery evidence for transcription; ``STT_SEGMENTS_PROTOCOL``.
    stt_segments_v1: bool = False
    tools: list[str] = Field(default_factory=list)
    inference: bool = False
    local_inference: bool = False
    inference_models: list[str] = Field(default_factory=list)
    inference_type: str | None = None
    channels: bool = False  # Can host channel adapters
    local_model_runtime: OllamaRuntimeCapability | None = None


class InferenceConfig(BaseModel):
    """Optional executor-side inference configuration."""

    type: str = "openai_compatible"
    endpoint: str | None = None
    api_key_secret: str | None = None
    default_model: str | None = None
    models: list[str] = Field(default_factory=list)
    provider_hint: str | None = None


class ResourceLimits(BaseModel):
    """Optional executor resource limits."""

    cpu: str | None = None
    memory: str | None = None
    timeout_seconds: int | None = None


class ExecutorConfig(BaseModel):
    """Configuration passed to an executor at spawn time."""

    executor_id: str
    program_runtime_executor_id: str | None = None
    tools: list[ToolDefinition] = Field(default_factory=list)
    tool_handlers: dict[str, Any] = Field(default_factory=dict, exclude=True)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    secrets: dict[str, str] = Field(default_factory=dict)
    inference: InferenceConfig | None = None
    controller_url: str | None = None
    controller_token: str | None = None
    resource_limits: ResourceLimits | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class EvaluationResult(BaseModel):
    """Intaris evaluate response."""

    call_id: str
    process_scope_digest: str | None = None
    decision: str
    reasoning: str | None = None
    risk: str | None = None
    path: str | None = None
    latency_ms: int = 0
    injection_detected: bool = False
    session_status: str | None = None
    status_reason: str | None = None


class ToolResult(BaseModel):
    """Executor or Intaris MCP tool result."""

    output: str
    is_error: bool = False
    duration_ms: int | None = None
    metadata: dict[str, Any] | None = None
    attachments: list[dict[str, Any]] | None = None
    # MCP ``structuredContent``: the typed result behind ``output``. Programs and
    # deterministic steps read it; the model sees ``output``.
    structured_content: dict[str, Any] | None = None


def is_wrapped_text_output(output_schema: Any) -> bool:
    """Whether an output schema is FastMCP's ``{"result": string}`` wrapper.

    FastMCP declares it for tools that return plain text. Their structured
    content only repeats that text, so callers use the text instead.
    """
    if (
        not isinstance(output_schema, dict)
        or output_schema.get("x-fastmcp-wrap-result") is not True
    ):
        return False
    properties = output_schema.get("properties")
    result_schema = properties.get("result") if isinstance(properties, dict) else None
    return isinstance(result_schema, dict) and result_schema.get("type") == "string"


class EscalationRecord(BaseModel):
    """Pending escalation record."""

    call_id: str
    session_id: str | None = None
    tool_name: str | None = None
    arguments_display: dict[str, Any] | None = None
    decision: str = "escalate"
    resolved: bool = False
    reasoning: str | None = None
    risk: str | None = None
    user_decision: str | None = None
    user_note: str | None = None
    resolved_at: str | None = None
    resolved_by: str | None = None


class ExecutorHandle(BaseModel):
    """Handle returned when an executor is spawned."""

    executor_id: str
    executor_type: str
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    capabilities: ExecutorCapabilities = Field(default_factory=ExecutorCapabilities)
    status: str = "ready"
    metadata: dict[str, Any] = Field(default_factory=dict)
