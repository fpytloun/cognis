"""Stored step profiles: the single owner of model-facing tool exposure.

A step profile decides which inventory tools a step sees directly, which stay
search-only, and (in hard mode) which exist for the step at all. Profiles are
rows in ``step_profiles``; the ``system:*`` seeds below are only the bootstrap
content and the resolver input when no store is configured (unit tests).

Execution-contract controller tools (``step_complete``, ``write_deliverable``,
questions, todo, the discovery kernel, ...) are owned by the step contract in
``AgentLoop._build_controller_tool_exposure``, not by profiles.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final

from cognis.models.tool import (
    ALL_PROFILE_GROUPS,
    ToolCapability,
    ToolDefinition,
    tool_capabilities,
    tool_matches_identifier,
    tool_profile_group,
)
from cognis.models.workflow import (
    StepDefinition,
    StepProfileConfig,
    StepProfileMode,
    StepToolOverrides,
)

logger = logging.getLogger(__name__)

SYSTEM_DEFAULT_PROFILE_ID = "system:default"
DIRECT_DEFAULT_PROFILE_ID = "system:direct-default"
# A distinct key from the pre-table integer counter ``internal.step_profile_revision``,
# which older controllers still increment during a rolling upgrade or after rollback.
STEP_PROFILE_REVISION_KEY = "internal.step_profile_store_revision"
# Pre-table storage, read once by bootstrap to import existing data.
LEGACY_STEP_PROFILE_OVERRIDES_SETTING_KEY = "workflow.step_profile_overrides"
LEGACY_STEP_PROFILE_CUSTOM_SETTING_KEY = "workflow.step_profiles_custom"
SOURCE_SELECTOR_PREFIX = "source:"
LEGACY_PROFILE_GROUP_MAP: dict[str, str] = {
    "lsp": "filesystem",
    "orchestration": "system",
    "workflow": "system",
    "tool_output": "system",
    "context": "system",
    "deliverable": "system",
    "artifact": "system",
    "schedule": "system",
    "datetime": "system",
}


@dataclass(frozen=True, slots=True)
class StepProfileDefinition:
    """One stored (or seeded) step profile."""

    profile_id: str
    name: str
    mode: StepProfileMode
    config: StepProfileConfig
    description: str = ""
    is_system: bool = False
    customized: bool = False
    revision: int = 1


@dataclass(frozen=True, slots=True)
class ResolvedStepProfile:
    """Effective profile policy for one step or turn.

    ``profile_id`` is the stored profile the step referenced (``None`` when it
    named none, which keeps step-run runtime metadata unchanged). ``config`` is
    the merged rule set with inheritance applied: ``deferred`` and
    ``agent_group_exposure`` are always concrete lists.
    """

    profile_id: str | None
    mode: StepProfileMode
    config: StepProfileConfig
    base_profile_id: str = SYSTEM_DEFAULT_PROFILE_ID
    # Which precedence level shaped this profile: step, task, agent or default.
    level: str = "step"
    # Hard profiles of less specific levels. Each one limits the step too, so a
    # more specific profile can never widen an enclosing hard boundary.
    boundaries: tuple[ResolvedStepProfile, ...] = ()


STEP_PROFILE_UNAVAILABLE: Final = "step_profile_unavailable"


class StepProfileUnavailableError(LookupError):
    """A step profile reference that can no longer be used.

    Raised by the registry for every reference (workflow step, conversation,
    task, agent, task step chat, document chat) to a deleted profile, or to one
    its referrer may no longer use. Callers surface it; nothing falls back to
    other rules.
    """

    code = STEP_PROFILE_UNAVAILABLE

    def __init__(self, profile_id: str, referenced_by: str, *, detail: str | None = None) -> None:
        self.profile_id = profile_id
        self.referenced_by = referenced_by
        reason = f": {detail}" if detail else f" (selected by the {referenced_by})."
        super().__init__(f"Step profile {profile_id!r} is no longer available{reason}")

    @property
    def message(self) -> str:
        """Return the user-facing message."""

        return str(self)

    def details(self) -> dict[str, str]:
        """Return the content-free structured details."""

        return {"profile_id": self.profile_id, "referenced_by": self.referenced_by}


def agent_step_profile_id(agent: Any) -> str | None:
    """Return an agent's own profile reference (``agent.tools.step_profile_id``)."""

    tools = getattr(agent, "tools", None)
    profile_id = tools.get("step_profile_id") if isinstance(tools, dict) else None
    return profile_id if isinstance(profile_id, str) and profile_id else None


def _caps(*values: ToolCapability) -> list[ToolCapability]:
    return list(values)


# Low-frequency tools that stay search-only on the default direct surface.
# They are seed data of ``system:default``; the stored row is authoritative.
_SEED_DEFERRED_ADMIN_TOOLS = (
    "manage_agents",
    "manage_mcp",
    "skill_write",
    "skill_patch",
    "skill_asset_write",
    "skill_asset_delete",
    "skill_delete",
    "skill_import_url",
    "skill_restore_version",
)
_SEED_DEFERRED_BUILTINS = (
    "artifact_list_recent",
    "artifact_search",
    "get_channel_delivery",
    "list_channel_accounts",
    "list_conversations",
    "read_channel_messages",
    "search_channel_targets",
    "send_channel_message",
    "summarize_conversation",
    "convert_timezone",
    "format_datetime",
    "image_edit",
    "image_generate",
    "knowledgebase_diagnostics",
    "knowledgebase_get",
    "knowledgebase_list",
    "knowledgebase_list_artifacts",
    "knowledgebase_list_jobs",
    "knowledgebase_status",
    "memory_add_batch",
    "memory_ask",
    "memory_categories",
    "memory_delete",
    "memory_delete_artifact",
    "memory_find",
    "memory_get_artifact",
    "memory_get_artifact_url",
    "memory_list",
    "memory_list_artifacts",
    "memory_save_artifact",
    "memory_update",
    "skill_export",
    "skill_list",
    "skill_versions",
    "read_task_deliverable",
    "web_crawl",
    "web_map",
    # Rarely used and large (recursive rule conditions); found through search_tools.
    "artifact_lifecycle_rule",
    # Testing a document's actions and custom views is occasional work.
    "deliverable_action_run",
    "deliverable_action_get",
    "deliverable_custom_preview",
)
SEED_DEFAULT_DEFERRED: tuple[str, ...] = (
    "source:local_mcp",
    "source:intaris_mcp",
    *_SEED_DEFERRED_ADMIN_TOOLS,
    *_SEED_DEFERRED_BUILTINS,
)

SEED_STEP_PROFILES: dict[str, StepProfileDefinition] = {
    SYSTEM_DEFAULT_PROFILE_ID: StepProfileDefinition(
        profile_id=SYSTEM_DEFAULT_PROFILE_ID,
        name="Default",
        description=(
            "Every authorized tool. Built-in and executor tools are exposed directly; "
            "MCP integrations and low-frequency tools stay discoverable through "
            "search_tools. Applies when no other profile is selected."
        ),
        mode=StepProfileMode.SOFT,
        config=StepProfileConfig(all_tools=True, deferred=list(SEED_DEFAULT_DEFERRED)),
        is_system=True,
    ),
    DIRECT_DEFAULT_PROFILE_ID: StepProfileDefinition(
        profile_id=DIRECT_DEFAULT_PROFILE_ID,
        name="Direct default",
        description=(
            "Interactive chats. Read-oriented tools are exposed directly, plus the "
            "agent's configured filesystem, shell, development and web groups; "
            "everything else stays discoverable."
        ),
        mode=StepProfileMode.SOFT,
        config=StepProfileConfig(
            matrix={
                "datetime": _caps(ToolCapability.READ),
                "filesystem": _caps(ToolCapability.READ),
                "memory": _caps(ToolCapability.READ, ToolCapability.WRITE),
                "conversations": _caps(ToolCapability.READ),
                "system": _caps(ToolCapability.READ),
                "web": _caps(ToolCapability.READ),
                "development": _caps(ToolCapability.READ),
            },
            tool_overrides=StepToolOverrides(
                include=["delegate", "create_task"],
                exclude=["get_status", "list_agents"],
            ),
            agent_group_exposure=["filesystem", "shell", "development", "web"],
        ),
        is_system=True,
    ),
    "system:general-task": StepProfileDefinition(
        profile_id="system:general-task",
        name="General task",
        description="General background tasks with read and write access to common tools.",
        mode=StepProfileMode.SOFT,
        config=StepProfileConfig(
            matrix={
                "datetime": _caps(ToolCapability.READ),
                "filesystem": _caps(ToolCapability.READ, ToolCapability.WRITE),
                "memory": _caps(ToolCapability.READ, ToolCapability.WRITE),
                "conversations": _caps(ToolCapability.READ),
                "shell": _caps(ToolCapability.WRITE, ToolCapability.PRIVILEGED),
                "system": _caps(ToolCapability.READ),
                "web": _caps(ToolCapability.READ),
                "development": _caps(ToolCapability.READ, ToolCapability.WRITE),
                "communication": _caps(ToolCapability.READ, ToolCapability.WRITE),
                "office": _caps(ToolCapability.READ, ToolCapability.WRITE),
                "personal": _caps(ToolCapability.READ, ToolCapability.WRITE),
            },
            tool_overrides=StepToolOverrides(
                include=["delegate"],
                exclude=["get_status", "list_agents"],
            ),
        ),
        is_system=True,
    ),
    "system:research": StepProfileDefinition(
        profile_id="system:research",
        name="Research",
        description="Read-heavy research across files, web, documents and communication.",
        mode=StepProfileMode.SOFT,
        config=StepProfileConfig(
            matrix={
                "datetime": _caps(ToolCapability.READ),
                "filesystem": _caps(ToolCapability.READ),
                "conversations": _caps(ToolCapability.READ),
                "system": _caps(ToolCapability.READ),
                "web": _caps(ToolCapability.READ),
                "development": _caps(ToolCapability.READ),
                "office": _caps(ToolCapability.READ),
                "communication": _caps(ToolCapability.READ),
                "personal": _caps(ToolCapability.READ),
            },
            tool_overrides=StepToolOverrides(
                include=["delegate"],
                exclude=["get_status", "list_agents"],
            ),
        ),
        is_system=True,
    ),
    "system:coding": StepProfileDefinition(
        profile_id="system:coding",
        name="Coding",
        description="Implementation work with filesystem, shell, browser and development tools.",
        mode=StepProfileMode.SOFT,
        config=StepProfileConfig(
            matrix={
                "browser": _caps(
                    ToolCapability.READ, ToolCapability.WRITE, ToolCapability.PRIVILEGED
                ),
                "filesystem": _caps(ToolCapability.READ, ToolCapability.WRITE),
                "conversations": _caps(ToolCapability.READ),
                "shell": _caps(ToolCapability.WRITE, ToolCapability.PRIVILEGED),
                "system": _caps(ToolCapability.READ),
                "web": _caps(ToolCapability.READ),
                "development": _caps(
                    ToolCapability.READ, ToolCapability.WRITE, ToolCapability.PRIVILEGED
                ),
            },
            tool_overrides=StepToolOverrides(
                include=["delegate"],
                exclude=["get_status", "list_agents"],
            ),
        ),
        is_system=True,
    ),
    "system:review": StepProfileDefinition(
        profile_id="system:review",
        name="Review",
        description="Read-only inspection of code, files and the web.",
        mode=StepProfileMode.SOFT,
        config=StepProfileConfig(
            matrix={
                "filesystem": _caps(ToolCapability.READ),
                "conversations": _caps(ToolCapability.READ),
                "system": _caps(ToolCapability.READ),
                "web": _caps(ToolCapability.READ),
                "development": _caps(ToolCapability.READ),
            },
            tool_overrides=StepToolOverrides(
                include=["delegate"],
                exclude=["get_status", "list_agents"],
            ),
        ),
        is_system=True,
    ),
    # Embedded document chat answers untrusted readers in the owner's context:
    # only the document itself, its declared actions and (when the document
    # allows it) revisions of that document.
    "system:document-chat": StepProfileDefinition(
        profile_id="system:document-chat",
        name="Document chat",
        description="Embedded document chat: read the document, run its declared actions, revise it and its declared data sources when allowed.",
        mode=StepProfileMode.HARD,
        config=StepProfileConfig(
            matrix={},
            tool_overrides=StepToolOverrides(
                include=[
                    "get_current_datetime",
                    "document_read",
                    "document_action_run",
                    "document_revise",
                    "data_sql",
                    "artifact_write",
                ],
                exclude=[],
            ),
            allow_tool_search=False,
        ),
        is_system=True,
    ),
}


def list_step_profile_definitions() -> list[StepProfileDefinition]:
    """Return the seeded step-profile definitions in stable order."""

    return list(SEED_STEP_PROFILES.values())


def normalize_profile_config(config: StepProfileConfig) -> StepProfileConfig:
    """Map legacy matrix groups and drop unknown or empty rows."""

    merged: dict[str, list[ToolCapability]] = {}
    for key, capabilities in config.matrix.items():
        normalized_key = LEGACY_PROFILE_GROUP_MAP.get(key, key)
        if normalized_key not in ALL_PROFILE_GROUPS or not capabilities:
            continue
        existing = merged.get(normalized_key, [])
        merged[normalized_key] = [*existing, *[cap for cap in capabilities if cap not in existing]]
    return config.model_copy(update={"matrix": merged})


class StepProfileRegistry:
    """Replica-local snapshot of stored step profiles.

    The snapshot is immutable between refreshes. ``ensure_current`` compares
    the shared revision counter (bumped in every mutation transaction) so every
    controller replica observes edits made through another replica on its next
    turn.
    """

    def __init__(
        self,
        session_factory: Any = None,
        definitions: Iterable[StepProfileDefinition] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._definitions: dict[str, StepProfileDefinition] = {
            definition.profile_id: definition
            for definition in (
                definitions if definitions is not None else SEED_STEP_PROFILES.values()
            )
        }
        self._revision: str | None = None
        self._refresh_lock = asyncio.Lock()

    @classmethod
    async def from_session_factory(cls, session_factory: Any) -> StepProfileRegistry:
        """Create a registry loaded from the store."""

        registry = cls(session_factory)
        await registry.refresh()
        return registry

    async def refresh(self) -> None:
        """Reload every stored profile and the shared revision."""

        async with self._refresh_lock:
            await self._reload()

    async def _reload(self) -> None:
        from cognis.store.step_profiles import list_step_profile_rows, read_step_profile_revision

        async with self._session_factory() as session:
            # Token first: a mutation committed between the two reads leaves an
            # older token with newer rows, which the next check reloads again.
            revision = await read_step_profile_revision(session)
            rows = await list_step_profile_rows(session)
        self._definitions = {row.profile_id: definition_from_row(row) for row in rows}
        self._revision = revision

    async def ensure_current(self) -> None:
        """Reload when another transaction changed any profile since the last load."""

        if self._session_factory is None:
            return
        from cognis.store.step_profiles import read_step_profile_revision

        async with self._session_factory() as session:
            revision = await read_step_profile_revision(session)
        if revision == self._revision:
            return
        async with self._refresh_lock:
            if revision != self._revision:
                await self._reload()

    def list_definitions(self) -> list[StepProfileDefinition]:
        """Return system profiles in seed order, then custom profiles by ID."""

        seeded = [
            self._definitions[profile_id]
            for profile_id in SEED_STEP_PROFILES
            if profile_id in self._definitions
        ]
        custom = sorted(
            (
                definition
                for profile_id, definition in self._definitions.items()
                if profile_id not in SEED_STEP_PROFILES
            ),
            key=lambda definition: definition.profile_id,
        )
        return [*seeded, *custom]

    def get_definition(self, profile_id: str) -> StepProfileDefinition | None:
        """Return one stored profile."""

        return self._definitions.get(profile_id)

    def require_definition(
        self, profile_id: str, referenced_by: str, *, hard: bool = False
    ) -> StepProfileDefinition:
        """Return a referenced profile or raise ``StepProfileUnavailableError``.

        System profiles are code-defined and cannot be deleted, so one without a
        stored row (a store that was not seeded yet) resolves to its seed.
        ``hard`` is for referrers that may only use hard profiles.
        """

        definition = self._definitions.get(profile_id) or SEED_STEP_PROFILES.get(profile_id)
        if definition is None:
            raise StepProfileUnavailableError(profile_id, referenced_by)
        if hard and definition.mode != StepProfileMode.HARD:
            raise StepProfileUnavailableError(
                profile_id, referenced_by, detail=f"the {referenced_by} needs a hard profile."
            )
        return definition

    def has_override(self, profile_id: str) -> bool:
        """Return whether a system profile was edited away from its seed."""

        definition = self._definitions.get(profile_id)
        return bool(definition is not None and definition.is_system and definition.customized)

    def is_custom(self, profile_id: str) -> bool:
        """Return whether a profile is user-created."""

        definition = self._definitions.get(profile_id)
        return bool(definition is not None and not definition.is_system)

    def resolve_step_profile(
        self,
        step: StepDefinition,
        *,
        conversation_profile_id: str | None = None,
        task_profile_id: str | None = None,
        agent_profile_id: str | None = None,
        step_is_contract: bool = False,
        step_referenced_by: str = "workflow step",
    ) -> ResolvedStepProfile:
        """Resolve a step's effective profile.

        Precedence is step > conversation > task > agent > default. With
        ``step_is_contract`` (interactive chat surfaces) the step only names the
        surface's contract profile, so it becomes the least specific level:
        conversation > agent > contract step.

        The most specific level that names a profile shapes exposure. Every hard
        profile at a less specific level becomes a boundary of the result. A step
        can make a referenced profile hard but never make a hard stored profile
        soft. Every reference must resolve: a profile that no longer exists raises
        ``StepProfileUnavailableError`` naming its referrer (``step_referenced_by``
        for the step's own reference) instead of falling back to other rules.
        """

        default = self._default_definition()
        stored = [
            self._stored_level(conversation_profile_id, "conversation", default),
            self._stored_level(task_profile_id, "task", default),
            self._stored_level(agent_profile_id, "agent", default),
        ]
        step_level = self._step_level(step, default, step_referenced_by)
        levels = [*stored, step_level] if step_is_contract else [step_level, *stored]
        # The default is the least specific level: a hard default limits every step.
        default_level = ResolvedStepProfile(
            profile_id=None,
            mode=default.mode,
            config=_concrete_config(default.config, default.config),
            level="default",
        )
        present = [level for level in levels if level is not None]
        if not present:
            return default_level
        shaping, *enclosing = present
        boundaries = tuple(
            level for level in (*enclosing, default_level) if level.mode == StepProfileMode.HARD
        )
        return replace(shaping, boundaries=boundaries) if boundaries else shaping

    def resolve_reference(self, profile_id: str, referenced_by: str) -> ResolvedStepProfile:
        """Resolve one stored profile reference on its own, with default inheritance."""

        return self._resolve_stored(profile_id, referenced_by, self._default_definition())

    def _default_definition(self) -> StepProfileDefinition:
        return (
            self._definitions.get(SYSTEM_DEFAULT_PROFILE_ID)
            or SEED_STEP_PROFILES[SYSTEM_DEFAULT_PROFILE_ID]
        )

    def _step_level(
        self, step: StepDefinition, default: StepProfileDefinition, referenced_by: str
    ) -> ResolvedStepProfile | None:
        if not step.step_profile_id and step.step_profile is None:
            # No profile named: a hard step without rules keeps its mode over the
            # default rules.
            if step.step_profile_mode != StepProfileMode.HARD:
                return None
            return ResolvedStepProfile(
                profile_id=None,
                mode=step.step_profile_mode,
                config=_concrete_config(default.config, default.config),
            )
        if not step.step_profile_id:
            # An inline profile without a stored base has only its own rules.
            return ResolvedStepProfile(
                profile_id=None,
                mode=step.step_profile_mode,
                config=_concrete_config(step.step_profile or StepProfileConfig(), default.config),
                base_profile_id=SYSTEM_DEFAULT_PROFILE_ID,
            )
        referenced = self.require_definition(step.step_profile_id, referenced_by)
        merged = _merge_profile_config(referenced.config, step.step_profile)
        hard = StepProfileMode.HARD in (step.step_profile_mode, referenced.mode)
        return ResolvedStepProfile(
            profile_id=referenced.profile_id,
            mode=StepProfileMode.HARD if hard else StepProfileMode.SOFT,
            config=_concrete_config(merged, default.config),
            base_profile_id=referenced.profile_id,
        )

    def _stored_level(
        self, profile_id: str | None, level: str, default: StepProfileDefinition
    ) -> ResolvedStepProfile | None:
        if not profile_id:
            return None
        return self._resolve_stored(profile_id, level, default)

    def _resolve_stored(
        self, profile_id: str, level: str, default: StepProfileDefinition
    ) -> ResolvedStepProfile:
        definition = self.require_definition(profile_id, level)
        return ResolvedStepProfile(
            profile_id=definition.profile_id,
            mode=definition.mode,
            config=_concrete_config(definition.config, default.config),
            base_profile_id=definition.profile_id,
            level=level,
        )


SEED_PROFILE_REGISTRY = StepProfileRegistry()


def resolve_step_profile(step: StepDefinition) -> ResolvedStepProfile:
    """Resolve a step against the seeded profiles (no store configured)."""

    return SEED_PROFILE_REGISTRY.resolve_step_profile(step)


def definition_from_row(row: Any) -> StepProfileDefinition:
    """Build a definition from a ``step_profiles`` row."""

    return StepProfileDefinition(
        profile_id=row.profile_id,
        name=row.name,
        description=row.description or "",
        mode=StepProfileMode(row.mode),
        config=normalize_profile_config(StepProfileConfig.model_validate(row.config or {})),
        is_system=bool(row.is_system),
        customized=bool(row.customized),
        revision=int(row.revision),
    )


def tool_matches_selector(tool: ToolDefinition, selector: str) -> bool:
    """Match a tool name, stable tool ID, skill raw name, or ``source:<type>``."""

    if selector.startswith(SOURCE_SELECTOR_PREFIX):
        return tool.source.type == selector.removeprefix(SOURCE_SELECTOR_PREFIX)
    return tool_matches_identifier(tool, selector)


def _matches_any(tool: ToolDefinition, selectors: Iterable[str]) -> bool:
    return any(tool_matches_selector(tool, selector) for selector in selectors)


def profile_matches_tool(tool: ToolDefinition, profile: ResolvedStepProfile) -> bool:
    """Return whether a tool matches a profile matrix."""

    allowed = profile.config.matrix.get(tool_profile_group(tool))
    if not allowed:
        return False
    return bool(tool_capabilities(tool) & set(allowed))


def step_profile_selects_tool(tool: ToolDefinition, profile: ResolvedStepProfile) -> bool:
    """Return whether the profile's rules select a tool (exclude wins)."""

    config = profile.config
    if _matches_any(tool, config.tool_overrides.exclude):
        return False
    if _matches_any(tool, config.tool_overrides.include):
        return True
    if config.all_tools:
        return True
    return profile_matches_tool(tool, profile)


def _within_boundaries(tool: ToolDefinition, profile: ResolvedStepProfile) -> bool:
    return all(step_profile_selects_tool(tool, boundary) for boundary in profile.boundaries)


def step_profile_allows_tool(tool: ToolDefinition, profile: ResolvedStepProfile) -> bool:
    """Return whether a tool exists for the step: soft keeps all but excluded tools."""

    if profile.mode == StepProfileMode.SOFT:
        allowed = not _matches_any(tool, profile.config.tool_overrides.exclude)
    else:
        allowed = step_profile_selects_tool(tool, profile)
    return allowed and _within_boundaries(tool, profile)


def channel_allowlist_boundary(policy: Mapping[str, Any]) -> ResolvedStepProfile:
    """Return a managed channel's creation allowlist as a hard boundary.

    A tool must be in both the snapshot and its explicit allowlist, as the
    external channel policy requires; an empty snapshot admits nothing.
    """

    snapshot = [str(value) for value in policy.get("tool_ids", []) or [] if value]
    allowlist = {str(value) for value in policy.get("explicit_tool_allowlist", []) or [] if value}
    return ResolvedStepProfile(
        profile_id=None,
        mode=StepProfileMode.HARD,
        config=StepProfileConfig(
            tool_overrides=StepToolOverrides(
                include=[tool_id for tool_id in snapshot if tool_id in allowlist]
            )
        ),
        level="channel",
    )


def channel_grant_admission(tool_name: str, profile: ResolvedStepProfile) -> bool | None:
    """Return the channel's own decision for tools its creation grant fixes, else None.

    The two child controls are part of every channel grant, so no other profile
    of the target agent can remove them. Grantable execution-contract tools
    (``write_deliverable``, ``attach_artifact``) are outside step profiles
    elsewhere; in a channel they exist only when granted.
    """

    from cognis.core.external_managed_policy import (
        MANAGED_CHANNEL_CONTROL_TOOL_IDS,
        MANAGED_CHANNEL_GRANTABLE_CONTROLLER_TOOLS,
    )

    tool_id = f"builtin:{tool_name}"
    if (
        tool_id not in MANAGED_CHANNEL_CONTROL_TOOL_IDS
        and tool_name not in MANAGED_CHANNEL_GRANTABLE_CONTROLLER_TOOLS
    ):
        return None
    channels = [boundary for boundary in profile.boundaries if boundary.level == "channel"]
    if not channels:
        return None
    return all(tool_id in boundary.config.tool_overrides.include for boundary in channels)


def with_boundary(
    profile: ResolvedStepProfile, boundary: ResolvedStepProfile
) -> ResolvedStepProfile:
    """Return the profile with one more hard boundary."""

    return replace(profile, boundaries=(*profile.boundaries, boundary))


def step_profile_is_hard(profile: ResolvedStepProfile) -> bool:
    """Return whether a hard profile limits the step, as its own mode or as a boundary."""

    return profile.mode == StepProfileMode.HARD or bool(profile.boundaries)


def step_profile_scope_admits(tool: ToolDefinition, profile: ResolvedStepProfile) -> bool:
    """Return whether the step's hard limits admit a tool at dispatch.

    Only hard rules are enforced at dispatch; a soft profile's exclusions shape
    exposure but never reject a call.
    """

    if profile.mode == StepProfileMode.HARD and not step_profile_selects_tool(tool, profile):
        return False
    return _within_boundaries(tool, profile)


def step_profile_exposes_directly(
    tool: ToolDefinition,
    profile: ResolvedStepProfile,
    *,
    configured_tool_groups: set[str] | None = None,
) -> bool:
    """Return whether an in-scope tool is a direct schema rather than search-only."""

    # Skill activation grants eligibility, never a direct schema (AGENTS.md).
    if tool.source.type == "skill":
        return False
    config = profile.config
    if _matches_any(tool, config.tool_overrides.include):
        return True
    if _matches_any(tool, config.deferred or ()):
        return False
    if (
        profile.mode == StepProfileMode.SOFT
        and not _matches_any(tool, config.tool_overrides.exclude)
        and tool_profile_group(tool) in (config.agent_group_exposure or ())
        and tool_profile_group(tool) in (configured_tool_groups or set())
    ):
        return True
    return step_profile_selects_tool(tool, profile)


def _merge_profile_config(
    base: StepProfileConfig,
    override: StepProfileConfig | None,
) -> StepProfileConfig:
    if override is None:
        return base
    matrix = dict(base.matrix)
    matrix.update(override.matrix)
    return StepProfileConfig(
        matrix=matrix,
        tool_overrides=StepToolOverrides(
            include=[*base.tool_overrides.include, *override.tool_overrides.include],
            exclude=[*base.tool_overrides.exclude, *override.tool_overrides.exclude],
        ),
        allow_tool_search=override.allow_tool_search,
        all_tools=override.all_tools if override.all_tools is not None else base.all_tools,
        deferred=override.deferred if override.deferred is not None else base.deferred,
        agent_group_exposure=(
            override.agent_group_exposure
            if override.agent_group_exposure is not None
            else base.agent_group_exposure
        ),
    )


def _concrete_config(config: StepProfileConfig, default: StepProfileConfig) -> StepProfileConfig:
    """Apply ``system:default`` inheritance so consumers never see unset fields.

    Stored configs are normalized when loaded; inline step configs keep their
    matrix keys exactly as authored, as before profiles became stored data.
    """

    return config.model_copy(
        update={
            "deferred": list(
                config.deferred if config.deferred is not None else default.deferred or ()
            ),
            "agent_group_exposure": list(config.agent_group_exposure or ()),
        }
    )


def serialize_profile_config(config: StepProfileConfig) -> dict[str, Any]:
    """Return the stored JSON form of a profile config."""

    return config.model_dump(mode="json")


def legacy_settings_profiles(
    overrides: Mapping[str, Any] | None,
    custom: Mapping[str, Any] | None,
) -> list[StepProfileDefinition]:
    """Translate the pre-table settings documents into definitions.

    Overrides of seeded profiles become customized system profiles that keep
    the seed's implicit rules (``agent_group_exposure`` of the direct default
    was keyed on the profile ID before it became data). Invalid entries are
    skipped exactly as the settings-backed registry skipped them.
    """

    definitions: list[StepProfileDefinition] = []
    for profile_id, payload in (overrides or {}).items():
        seed = SEED_STEP_PROFILES.get(profile_id) if isinstance(profile_id, str) else None
        if seed is None or not isinstance(payload, Mapping):
            continue
        definition = _legacy_definition(profile_id, payload, seed=seed)
        if definition is not None:
            definitions.append(definition)
    for profile_id, payload in (custom or {}).items():
        if not isinstance(profile_id, str) or not profile_id or profile_id in SEED_STEP_PROFILES:
            continue
        if not isinstance(payload, Mapping):
            continue
        definition = _legacy_definition(profile_id, payload, seed=None)
        if definition is not None:
            definitions.append(definition)
    return definitions


def _legacy_definition(
    profile_id: str,
    payload: Mapping[str, Any],
    *,
    seed: StepProfileDefinition | None,
) -> StepProfileDefinition | None:
    try:
        raw_config = payload.get("config")
        config = normalize_profile_config(
            StepProfileConfig.model_validate(raw_config if isinstance(raw_config, dict) else {})
        )
        raw_mode = payload.get("mode")
        mode = StepProfileMode(str(raw_mode)) if isinstance(raw_mode, str) and raw_mode else None
    except ValueError:
        logger.warning(
            "step profiles: skipped invalid legacy settings profile",
            extra={"extra_data": {"profile_id": profile_id}},
        )
        return None
    raw_name = payload.get("name")
    if seed is not None:
        if seed.config.agent_group_exposure is not None and config.agent_group_exposure is None:
            config = config.model_copy(
                update={"agent_group_exposure": list(seed.config.agent_group_exposure)}
            )
        return replace(
            seed,
            name=str(raw_name) if isinstance(raw_name, str) and raw_name else seed.name,
            mode=mode or seed.mode,
            config=config,
            customized=True,
        )
    return StepProfileDefinition(
        profile_id=profile_id,
        name=str(raw_name) if isinstance(raw_name, str) and raw_name else profile_id,
        mode=mode or StepProfileMode.SOFT,
        config=config,
    )
