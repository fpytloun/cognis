"""Transport-agnostic slash command dispatch.

CommandDispatcher handles all slash commands (``/compact``, ``/new``,
``/model``, ``/thinking``, ``/fast``, ``/context``, ``/info``, ``/lsp``, ``/help``,
``/task``, ``/research``, ``/implement``, ``/delegate``, ``/approve``,
``/deny``, ``/retry``, ``/continue``) without any dependency on WebSocket or
other transport layers.

Each command returns a ``CommandResult`` that the transport layer renders
into its native format (WS JSON, REST response, CLI output, etc.).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, field
from typing import Any, cast

from cognis.core.agent_direct import is_agent_direct_context
from cognis.core.agent_loop import PauseResolution, PendingPause
from cognis.core.agent_profiles import (
    resolve_agent_profile,
    resolve_conversation_agent_profile,
)
from cognis.core.chat_modes import CHAT_MODE_CONTEXT_KEY, ChatMode, chat_mode_system_message
from cognis.core.compaction import live_compaction_instruction
from cognis.core.detached_inference import detached_summary_request, prepare_detached_inference
from cognis.core.events import Event, EventType
from cognis.core.inference_preparation import AuxiliaryInference
from cognis.core.legacy_approvals import escalation_call_id, resolve_legacy_approval
from cognis.core.long_lived_chat import is_channel_context_type, is_long_lived_chat_context
from cognis.core.notifications import NotificationType
from cognis.core.project_access import (
    ProjectAssignmentError,
    change_conversation_project,
    project_assignment_refusal,
)
from cognis.core.runtime_selection import (
    RuntimeSelectionPlan,
    persist_runtime_selection,
    resolve_runtime_selection,
)
from cognis.logging import get_logger
from cognis.models.agent import AgentDefinition
from cognis.models.session import (
    ConversationContext,
    ConversationModel,
    SessionEvent,
    SessionModel,
    SessionTransition,
)
from cognis.models.task import TaskDelivery
from cognis.providers.guardrails.event_keys import event_idempotency_key
from cognis.providers.llm.reasoning import (
    normalize_reasoning_effort,
    reasoning_efforts_for_model,
)

logger = get_logger(__name__)

_EXECUTION_PATH_CONTEXT_KEYS = frozenset({"workspace_root", "working_directory"})
_EXACT_SYSTEM_SLASH_COMMANDS = frozenset(
    {
        "/compact",
        "/recap",
        "/summarize",
        "/new",
        "/reset",
        "/clear",
        "/fork",
        "/undo",
        "/redo",
        "/context",
        "/plan",
        "/build",
        "/default",
        "/info",
        "/lsp",
        "/help",
        "/yolo",
        "/btw",
        "/goal",
        "/loop",
    }
)
_PREFIX_SYSTEM_SLASH_COMMANDS = frozenset(
    {
        "/loop",
        "/handoff",
        "/fork",
        "/model",
        "/thinking",
        "/fast",
        "/yolo",
        "/profile",
        "/skill",
        "/hook",
        "/executor",
        "/project",
        "/task",
        "/research",
        "/implement",
        "/delegate",
        "/approve",
        "/deny",
        "/retry",
        "/continue",
        "/stop",
        "/cancel",
        "/benchmark",
        "/btw",
        "/goal",
    }
)


def normalize_slash_command_message(value: str) -> str:
    stripped = value.strip()
    if not stripped.startswith("/"):
        return stripped
    return f"/{stripped[1:].lstrip()}"


def is_side_thread_command(value: str) -> bool:
    """Return whether a message is ``/btw``, which never touches the main session."""
    stripped = normalize_slash_command_message(value)
    return stripped == "/btw" or stripped.startswith("/btw ")


def side_thread_question(value: str) -> str:
    """Return the question of a ``/btw`` message."""
    return normalize_slash_command_message(value)[len("/btw") :].strip()


def is_system_slash_command_message(value: str) -> bool:
    """Return true for slash commands handled by the command dispatcher."""

    normalized = normalize_slash_command_message(value)
    if normalized in _EXACT_SYSTEM_SLASH_COMMANDS:
        return True
    return any(
        normalized == command or normalized.startswith(f"{command} ")
        for command in _PREFIX_SYSTEM_SLASH_COMMANDS
    )


async def _merge_current_context_data(
    db_session: Any,
    conversation_id: str,
    *,
    set_values: dict[str, Any] | None = None,
    remove: Iterable[str] = (),
) -> None:
    """Change only the given ``context_data`` keys on the row-locked current record."""

    from cognis.store.queries import (
        get_conversation_for_update,
        update_conversation_context_data,
    )

    row = await get_conversation_for_update(db_session, conversation_id)
    if row is None:
        return
    data = dict(row.context_data or {})
    for key in remove:
        data.pop(key, None)
    data.update(set_values or {})
    await update_conversation_context_data(db_session, conversation_id, context_data=data)


def _without_execution_paths(platform_data: dict[str, Any] | None) -> dict[str, Any]:
    """Return conversation platform data without persisted execution paths."""

    payload = dict(platform_data or {})
    return {key: value for key, value in payload.items() if key not in _EXECUTION_PATH_CONTEXT_KEYS}


def _find_gate_revise_action(pause: Any) -> str | None:
    """Return the first revise(...) action available on a pending gate."""

    for option in pause.options or []:
        if not isinstance(option, dict):
            continue
        action = option.get("action")
        if isinstance(action, str) and action.startswith("revise(") and action.endswith(")"):
            return action
    return None


def _gate_offers_action(pause: Any, action: str) -> bool:
    """Return whether a pending gate explicitly offers an action."""

    for option in pause.options or []:
        if not isinstance(option, dict):
            continue
        option_action = option.get("action")
        if option_action == action:
            return True
    return False


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CommandResult:
    """Result of a slash command execution.

    The ``type`` field indicates how the transport layer should render
    the result:
    - ``system_message``: display ``text`` as a system message
    - ``session_compacted``: session was compacted, ``data`` has details
    - ``conversation_created``: new conversation created, ``data`` has IDs
    - ``session_reset``: session was reset, ``data`` has IDs
    - ``history_rebased``: active conversation history was undone/redone
    - ``error``: command failed, ``text`` has the error message
    - ``queued``: message queued (escalation pending), ``data`` has reason
    """

    type: str
    text: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SlashCommandSuggestion:
    """A slash command or slash command parameter suggestion."""

    kind: str
    command: str
    value: str
    label: str
    insert_text: str
    description: str | None = None
    suffix: str = "none"
    badges: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _SlashCommandMetadata:
    command: str
    description: str
    accepts_argument: bool = False
    parameter_suggestions: bool = False


_SLASH_COMMAND_METADATA: tuple[_SlashCommandMetadata, ...] = (
    _SlashCommandMetadata("/help", "Show available commands"),
    _SlashCommandMetadata("/model", "List or switch LLM model", True, True),
    _SlashCommandMetadata("/thinking", "Set reasoning effort", True, True),
    _SlashCommandMetadata("/fast", "Enable or disable fast model mode", True, True),
    _SlashCommandMetadata(
        "/yolo", "DANGEROUS: allow evaluated denials in this chat; /yolo off to reset", True
    ),
    _SlashCommandMetadata("/profile", "List or switch agent runtime profile", True, True),
    _SlashCommandMetadata("/skill", "List or load a skill into this session", True, True),
    _SlashCommandMetadata("/hook", "List or manually run an assigned hook", True, True),
    _SlashCommandMetadata("/executor", "Show or switch active executor", True, True),
    _SlashCommandMetadata(
        "/project", "Show, set, or clear this topic chat's project (none clears)", True, True
    ),
    _SlashCommandMetadata("/context", "Show context usage"),
    _SlashCommandMetadata("/info", "Show session details"),
    _SlashCommandMetadata(
        "/benchmark",
        "Run a bounded local-runtime benchmark (quick or full)",
        True,
        True,
    ),
    _SlashCommandMetadata("/lsp", "Show LSP diagnostics status"),
    _SlashCommandMetadata("/plan", "Planning mode; add text for one-shot planning", True),
    _SlashCommandMetadata("/build", "Build/implementation mode; add text for one-shot build", True),
    _SlashCommandMetadata(
        "/default",
        "Return to agent default mode; add text for one-shot default",
        True,
    ),
    _SlashCommandMetadata("/compact", "Compact conversation"),
    _SlashCommandMetadata("/recap", "Summarize work in this conversation"),
    _SlashCommandMetadata("/handoff", "Prepare a handoff for another conversation or agent", True),
    _SlashCommandMetadata("/summarize", "Alias for /compact"),
    _SlashCommandMetadata("/fork", "Fork conversation; add text to start the fork", True),
    _SlashCommandMetadata("/btw", "Ask a private side question about this chat", True),
    _SlashCommandMetadata(
        "/goal", "Keep working until a condition is met (status, clear, resume)", True
    ),
    _SlashCommandMetadata(
        "/loop", "Repeat a prompt in this chat: /loop [30m] <prompt>, list, stop, run", True, True
    ),
    _SlashCommandMetadata("/task", "Create a background task", True),
    _SlashCommandMetadata("/research", "Start a research task", True),
    _SlashCommandMetadata("/implement", "Start an implementation task", True),
    _SlashCommandMetadata("/delegate", "Delegate a bounded sub-task", True),
    _SlashCommandMetadata("/undo", "Undo the last user turn in this chat"),
    _SlashCommandMetadata("/redo", "Redo the last undone turn in this chat"),
    _SlashCommandMetadata("/new", "Start new conversation"),
    _SlashCommandMetadata("/reset", "Alias for /new"),
    _SlashCommandMetadata("/clear", "Alias for /new"),
    _SlashCommandMetadata("/stop", "Stop current work"),
    _SlashCommandMetadata("/cancel", "Alias for /stop"),
    _SlashCommandMetadata("/approve", "Approve tool escalation", True),
    _SlashCommandMetadata("/deny", "Deny tool escalation", True),
    _SlashCommandMetadata("/retry", "Retry paused workflow gate", True),
    _SlashCommandMetadata("/continue", "Continue paused workflow gate", True),
)
_SLASH_COMMAND_METADATA_BY_COMMAND = {item.command: item for item in _SLASH_COMMAND_METADATA}
_PARAMETER_SUGGESTION_COMMANDS = frozenset(
    item.command for item in _SLASH_COMMAND_METADATA if item.parameter_suggestions
)


def _parse_slash_suggestion_input(value: str) -> tuple[str, str, str] | None:
    """Parse raw composer text into command or parameter suggestion mode."""

    stripped = value.strip()
    if not stripped.startswith("/"):
        return None
    normalized = normalize_slash_command_message(value)
    if not normalized.startswith("/"):
        return None
    has_trailing_space = bool(value) and value[-1].isspace()
    if has_trailing_space and normalized in _SLASH_COMMAND_METADATA_BY_COMMAND:
        return ("parameter", normalized, "")
    if " " not in normalized:
        return ("command", "", normalized.lower())
    command, partial = normalized.split(" ", 1)
    return ("parameter", command.lower(), partial.strip())


def _suggest_commands(
    partial: str, *, limit: int, hidden: frozenset[str] = frozenset()
) -> list[SlashCommandSuggestion]:
    suggestions: list[SlashCommandSuggestion] = []
    for metadata in _SLASH_COMMAND_METADATA:
        if metadata.command in hidden:
            continue
        if partial and not metadata.command.startswith(partial):
            continue
        suffix = "space" if metadata.accepts_argument else "none"
        insert_text = f"{metadata.command} " if metadata.accepts_argument else metadata.command
        suggestions.append(
            SlashCommandSuggestion(
                kind="command",
                command=metadata.command,
                value=metadata.command,
                label=metadata.command,
                description=metadata.description,
                insert_text=insert_text,
                suffix=suffix,
            )
        )
        if len(suggestions) >= limit:
            break
    return suggestions


def _matches_suggestion(partial: str, *values: str | None) -> bool:
    if not partial:
        return True
    normalized = partial.casefold()
    return any(normalized in value.casefold() for value in values if value)


def _ranked(values: list[Any], partial: str, value_getter: Any, label_getter: Any) -> list[Any]:
    if not partial:
        return values
    normalized = partial.casefold()

    def rank(indexed: tuple[int, Any]) -> tuple[int, int]:
        index, item = indexed
        value = str(value_getter(item) or "")
        label = str(label_getter(item) or "")
        value_key = value.casefold()
        label_key = label.casefold()
        if value_key == normalized:
            score = 0
        elif value_key.startswith(normalized):
            score = 1
        elif label_key.startswith(normalized):
            score = 2
        else:
            score = 3
        return (score, index)

    return [item for _, item in sorted(enumerate(values), key=rank)]


# ---------------------------------------------------------------------------
# CommandDispatcher
# ---------------------------------------------------------------------------


class CommandDispatcher:
    """Transport-agnostic slash command handler.

    Call ``dispatch()`` with the raw message content. If the content is
    a recognized slash command, the command is executed and a
    ``CommandResult`` is returned. If not a command, returns ``None``.
    """

    def __init__(
        self,
        *,
        session_factory: Any,
        session_manager: Any,
        session_cache: Any,
        compaction_strategy: Any,
        providers: Any,
        pause_waiter: Any,
        notification_service: Any,
        turn_scheduler: Any | None = None,
        recap_service: Any | None = None,
        handoff_service: Any | None = None,
        skill_runtime_factory: Any | None = None,
        artifact_store: Any | None = None,
        hook_runtime: Any | None = None,
        side_thread_service: Any | None = None,
        goal_service: Any | None = None,
        conversation_drivers: Any | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._conversation_drivers = conversation_drivers
        self._session_manager = session_manager
        self._session_cache = session_cache
        self._compaction_strategy = compaction_strategy
        self._providers = providers
        self._pause_waiter = pause_waiter
        self._notification_service = notification_service
        self._turn_scheduler = turn_scheduler
        self._recap_service = recap_service
        self._handoff_service = handoff_service
        self._skill_runtime_factory = skill_runtime_factory
        self._artifact_store = artifact_store
        self._hook_runtime = hook_runtime
        self._side_thread_service = side_thread_service
        self._goal_service = goal_service

    @property
    def _task_queue(self) -> Any | None:
        return getattr(self._turn_scheduler, "_task_queue", None)

    async def _handle_btw(
        self, question: str, *, conversation: Any, user_email: str, surface: bool
    ) -> CommandResult:
        from cognis.core.side_threads import SideThreadError

        if not surface:
            return CommandResult(type="error", text="/btw is available in the web and app chat.")
        if not question:
            return CommandResult(type="error", text="Usage: /btw <question>")
        if self._side_thread_service is None:
            return CommandResult(type="error", text="Side threads are unavailable.")
        try:
            view = await self._side_thread_service.create(
                user_email=user_email,
                conversation_id=conversation.conversation_id,
                kind="btw",
                question=question,
            )
        except SideThreadError as exc:
            # The HTTP command route surfaces the status (429 limit, 409 busy).
            return CommandResult(
                type="error",
                text=exc.message,
                data={"code": exc.code, "http_status": exc.status},
            )
        # Only the id is durable in the command receipt; transports hydrate the view.
        return CommandResult(type="side_thread_started", data={"thread_id": view.thread_id})

    async def _handle_goal(
        self, argument: str, *, conversation: Any, user_email: str
    ) -> CommandResult:
        from cognis.core.conversation_goal import GoalError, goal_subtitle, parse_goal_arguments

        if self._goal_service is None or self._turn_scheduler is None:
            return CommandResult(type="error", text="Goals are unavailable.")
        conversation_id = conversation.conversation_id
        try:
            if not argument:
                goal = await self._goal_service.get(conversation_id, user_email)
                if goal is None:
                    text = "No goal is set. Use /goal <condition> [--max N] to set one."
                else:
                    text = f"Goal ({goal.status}): {goal.condition}\n{goal_subtitle(goal)}"
                return CommandResult(type="system_message", text=text)
            if argument == "clear":
                removed = await self._goal_service.clear(conversation_id, user_email)
                return CommandResult(
                    type="system_message",
                    text="Goal cleared." if removed else "No goal is set.",
                )
            if argument == "resume":
                goal = await self._goal_service.resume(conversation_id, user_email)
                return CommandResult(
                    type="system_message",
                    text=f"Goal resumed: {goal.condition}\n{goal_subtitle(goal)}",
                )
            condition, max_turns = parse_goal_arguments(argument)
            goal, replaced = await self._goal_service.set_goal(
                conversation_id, user_email, condition=condition, max_turns=max_turns
            )
        except GoalError as exc:
            return CommandResult(type="error", text=str(exc))
        text = f"Goal set (up to {goal.max_turns} turns): {goal.condition}"
        if replaced is not None:
            text += f"\nReplaced the previous goal: {replaced.condition}"
        return CommandResult(type="system_message", text=text, data={"command": "/goal"})

    async def _handle_hook(
        self, selector: str, conversation: Any, session: Any, user_email: str, busy: bool
    ) -> CommandResult:
        from cognis.core.hooks import HookError

        if self._hook_runtime is None:
            return CommandResult(type="error", text="Hooks are unavailable.")
        try:
            if not selector:
                hooks = await self._hook_runtime.manual_hooks(conversation, user_email)
                lines = [
                    "Assigned hooks — run `/hook <name or id>` (bypasses timer and condition):"
                ]
                for hook_id, definition, enabled in hooks:
                    status = "enabled" if enabled else "disabled — manual only"
                    lines.append(
                        f"- **{definition.name}** ({status}) — {definition.description}\n"
                        f"  `/hook {definition.name}` (ID: `{hook_id}`)"
                    )
                return CommandResult(
                    type="system_message",
                    text="\n".join(lines)
                    if hooks
                    else "No assigned hooks support manual execution.",
                )
            if await self._has_busy_turn(conversation.conversation_id, fallback=busy):
                raise HookError("Wait for the current turn to finish.")
            run = await self._hook_runtime.run_manual(conversation, session, user_email, selector)
            return CommandResult(
                type="hook_started",
                data={"hook_run_id": run.run_id},
            )
        except HookError as exc:
            return CommandResult(type="error", text=str(exc))

    async def _handle_loop(
        self, argument: str, *, conversation: Any, user_email: str
    ) -> CommandResult:
        """Handle ``/loop``: create, list, stop, or run loops of this conversation."""
        from cognis.core.conversation_drivers import (
            LoopError,
            describe_cadence,
            parse_loop_command,
        )
        from cognis.core.followups import format_loop_duration

        drivers = self._conversation_drivers
        if drivers is None:
            return CommandResult(type="error", text="Loops are unavailable.")
        conversation_id = conversation.conversation_id

        def when(value: Any) -> str:
            return value.strftime("%Y-%m-%d %H:%M UTC") if value is not None else "-"

        def line(view: Any) -> str:
            limit = f"/{view.max_iterations}" if view.max_iterations else ""
            if view.status == "failed":
                state = "failed"
            elif view.running:
                state = "running"
            elif view.deferred:
                state = "waiting for the chat"
            else:
                state = f"next {when(view.next_fire_at)}"
            prompt = view.prompt if len(view.prompt) <= 80 else view.prompt[:77] + "..."
            return (
                f"- `{view.driver_id}` {describe_cadence(view)} · #{view.iterations}{limit} · "
                f"{state} — {prompt}"
            )

        async def resolve(target: str | None, verb: str) -> str:
            if target is not None:
                return target
            loops = await drivers.list_loops(conversation_id, user_email)
            if len(loops) == 1:
                return str(loops[0].driver_id)
            if not loops:
                raise LoopError("No loops in this chat.")
            raise LoopError(f"Several loops run here; use /loop {verb} <id>.")

        try:
            command = parse_loop_command(argument)
            if command.action == "list":
                loops = await drivers.list_loops(conversation_id, user_email)
                if not loops:
                    return CommandResult(
                        type="system_message",
                        text="No loops in this chat. Start one with /loop [30m] <prompt>.",
                    )
                return CommandResult(
                    type="system_message",
                    text="\n".join(["Loops:", *(line(view) for view in loops)]),
                )
            if command.action == "stop":
                if command.target == "all":
                    stopped = await drivers.stop_all(conversation_id, user_email)
                    return CommandResult(
                        type="system_message",
                        text=f"Stopped {len(stopped)} loop{'s' if len(stopped) != 1 else ''}.",
                    )
                view = await drivers.stop(await resolve(command.target, "stop"), user_email)
                return CommandResult(type="system_message", text=f"Stopped {view.driver_id}.")
            if command.action == "run":
                view = await drivers.run_now(await resolve(command.target, "run"), user_email)
                return CommandResult(
                    type="system_message",
                    text=f"{view.driver_id} runs now, or as soon as the chat is idle.",
                )
            assert command.prompt is not None
            view = await drivers.create_loop(
                conversation_id=conversation_id,
                owner_email=user_email,
                prompt=command.prompt,
                interval_seconds=command.interval_seconds,
                expires_in_seconds=command.expires_in_seconds,
                max_iterations=command.max_iterations,
            )
        except LoopError as exc:
            return CommandResult(type="error", text=exc.message, data={"code": exc.code})
        cadence = describe_cadence(view)
        if view.trigger == "interval" and view.effective_interval_seconds != view.interval_seconds:
            cadence = (
                f"every {format_loop_duration(view.interval_seconds)} "
                f"(runs {format_loop_duration(view.effective_interval_seconds)} after each "
                "iteration ends, inside the prompt cache)"
            )
        limit = f" · max {view.max_iterations} iterations" if view.max_iterations else ""
        return CommandResult(
            type="system_message",
            text=(
                f"Started {view.driver_id}: {cadence}{limit} · expires {when(view.expires_at)}. "
                f"The first iteration runs now. Stop it with /loop stop {view.driver_id}."
            ),
            data={"loop_id": view.driver_id},
        )

    async def _suggest_loops(
        self, conversation: Any, user_email: str, partial: str, *, limit: int
    ) -> list[SlashCommandSuggestion]:
        """Suggest ``/loop`` subcommands and this chat's loop ids."""
        options: list[tuple[str, str]] = [
            ("30m ", "Repeat a prompt every 30 minutes"),
            ("stop", "Stop this chat's loop"),
            ("stop all", "Stop every loop in this chat"),
            ("run", "Run this chat's loop now"),
        ]
        if self._conversation_drivers is not None:
            for view in await self._conversation_drivers.list_loops(
                conversation.conversation_id, user_email
            ):
                summary = view.prompt if len(view.prompt) <= 60 else view.prompt[:57] + "..."
                options.append((f"stop {view.driver_id}", f"Stop: {summary}"))
                options.append((f"run {view.driver_id}", f"Run now: {summary}"))
        return [
            SlashCommandSuggestion(
                kind="parameter",
                command="/loop",
                value=value.strip(),
                label=value.strip(),
                description=description,
                insert_text=f"/loop {value}",
            )
            for value, description in options
            if not partial or value.startswith(partial)
        ][:limit]

    def _agent_loop(self) -> Any | None:
        return getattr(self._turn_scheduler, "_agent_loop", None)

    async def _publish_compaction_event(
        self,
        event_type: EventType,
        data: dict[str, Any],
        *,
        session: SessionModel | None = None,
    ) -> None:
        if event_type in {
            EventType.SESSION_COMPACTION_STARTED,
            EventType.SESSION_COMPACTION_FINISHED,
        }:
            persist_terminal = getattr(
                self._agent_loop(),
                "persist_compaction_lifecycle"
                if event_type == EventType.SESSION_COMPACTION_STARTED
                else "persist_compaction_terminal",
                None,
            )
            if callable(persist_terminal):
                if session is None:
                    raise RuntimeError("Cannot persist terminal compaction event without a session")
                await persist_terminal(session, data)
        event_bus = getattr(self._agent_loop(), "event_bus", None)
        publish = getattr(event_bus, "publish", None)
        if callable(publish):
            await publish(Event(type=event_type, data=data))

    @contextlib.asynccontextmanager
    async def _hold_session_lock(self, session_id: str) -> AsyncIterator[None]:
        agent_loop = self._agent_loop()
        hold_session_lock = getattr(agent_loop, "hold_session_lock", None)
        if not callable(hold_session_lock):
            yield
            return
        async with hold_session_lock(session_id):
            yield

    @contextlib.asynccontextmanager
    async def _hold_turn_admission_lock(self, conversation_id: str) -> AsyncIterator[None]:
        """Serialize lifecycle commands with turn admission for one conversation."""

        lock_getter = getattr(self._turn_scheduler, "turn_admission_lock", None)
        if not callable(lock_getter):
            yield
            return
        async with lock_getter(conversation_id):
            yield

    async def _has_busy_turn(self, conversation_id: str, *, fallback: bool) -> bool:
        """Read authoritative turn ownership while holding the admission lock."""

        if self._turn_scheduler is None:
            return fallback
        durable_running = getattr(self._turn_scheduler, "durable_running_turn_state", None)
        if callable(durable_running) and await durable_running(conversation_id) is not None:
            return True
        has_active_turn = getattr(self._turn_scheduler, "has_active_turn", None)
        if callable(has_active_turn):
            return fallback or bool(has_active_turn(conversation_id))
        return fallback

    async def _reload_runtime_if_available(
        self,
        conversation_id: str,
    ) -> tuple[ConversationModel, SessionModel, AgentDefinition, bool] | None:
        loader = getattr(self._turn_scheduler, "_load_conversation_runtime", None)
        if not callable(loader):
            return None
        return cast(
            tuple[ConversationModel, SessionModel, AgentDefinition, bool] | None,
            await loader(conversation_id),
        )

    async def suggest(
        self,
        command_input: str,
        *,
        conversation: ConversationModel,
        session: SessionModel | None,
        agent: AgentDefinition,
        user_email: str,
        limit: int = 12,
    ) -> list[SlashCommandSuggestion]:
        """Return read-only slash command suggestions for the current runtime."""

        parsed = _parse_slash_suggestion_input(command_input)
        if parsed is None:
            return []
        mode, command, partial = parsed
        bounded_limit = max(1, min(limit, 50))
        if mode == "command":
            hidden = (
                frozenset({"/project"})
                if project_assignment_refusal(conversation) is not None
                else frozenset()
            )
            return _suggest_commands(partial, limit=bounded_limit, hidden=hidden)
        if command not in _PARAMETER_SUGGESTION_COMMANDS:
            return []
        if command == "/loop":
            return await self._suggest_loops(conversation, user_email, partial, limit=bounded_limit)
        if command != "/hook" and partial and any(char.isspace() for char in partial.strip()):
            return []
        if command == "/hook":
            from cognis.core.hooks import HookError

            if self._hook_runtime is None:
                return []
            try:
                hooks = await self._hook_runtime.manual_hooks(conversation, user_email)
            except HookError:
                return []
            return [
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/hook",
                    value=definition.name,
                    label=definition.name + (" (disabled)" if not enabled else ""),
                    description=("Enabled" if enabled else "Disabled — manual only")
                    + ": "
                    + definition.description,
                    insert_text=f"/hook {definition.name}"
                    if sum(h[1].name.casefold() == definition.name.casefold() for h in hooks) == 1
                    else f"/hook {hook_id}",
                )
                for hook_id, definition, enabled in hooks
                if _matches_suggestion(partial, hook_id, definition.name, definition.description)
            ][:bounded_limit]
        if command == "/model":
            return await self._suggest_models(
                session,
                partial,
                conversation=conversation,
                agent=agent,
                user_email=user_email,
                limit=bounded_limit,
            )
        if command == "/thinking":
            return await self._suggest_thinking_levels(
                session,
                partial,
                conversation=conversation,
                agent=agent,
                user_email=user_email,
                limit=bounded_limit,
            )
        if command == "/fast":
            return [
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/fast",
                    value=value,
                    label=value,
                    description=description,
                    insert_text=f"/fast {value}",
                )
                for value, description in (
                    ("on", "Enable fast mode when supported"),
                    ("off", "Disable fast mode"),
                    ("default", "Use the agent or profile setting"),
                )
                if _matches_suggestion(partial, value, description)
            ][:bounded_limit]
        if command == "/profile":
            return self._suggest_profiles(
                conversation, session, agent, partial, limit=bounded_limit
            )
        if command == "/skill":
            return await self._suggest_skills(
                session,
                agent,
                user_email,
                partial,
                limit=bounded_limit,
            )
        if command == "/project":
            return await self._suggest_projects(
                conversation, user_email, partial, limit=bounded_limit
            )
        if command == "/executor":
            return await self._suggest_executors(
                conversation,
                agent,
                user_email,
                partial,
                limit=bounded_limit,
            )
        if command == "/benchmark":
            return [
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/benchmark",
                    value=mode,
                    label=mode,
                    description=description,
                    insert_text=f"/benchmark {mode}",
                )
                for mode, description in (
                    ("quick", "Short local-runtime benchmark"),
                    ("full", "Extended local-runtime benchmark"),
                )
                if _matches_suggestion(partial, mode)
            ][:bounded_limit]
        return []

    async def _suggest_models(
        self,
        session: SessionModel | None,
        partial: str,
        *,
        conversation: ConversationModel,
        agent: AgentDefinition,
        user_email: str,
        limit: int,
    ) -> list[SlashCommandSuggestion]:
        try:
            if hasattr(self._providers.llm, "list_model_references"):
                model_refs = await self._providers.llm.list_model_references(
                    acting_user_email=user_email
                )
            else:
                model_refs = [
                    {"value": model_id, "model_id": model_id, "provider_id": None}
                    for model_id in await self._providers.llm.list_model_ids()
                ]
        except Exception:
            model_refs = []
        current_model, current_provider = await self._current_model_target(
            session, conversation=conversation, agent=agent, user_email=user_email
        )
        matches = [
            ref
            for ref in model_refs
            if _matches_suggestion(partial, str(ref.get("value") or ""))
            or _matches_suggestion(partial, str(ref.get("model_id") or ""))
        ]
        matches = _ranked(
            matches,
            partial,
            lambda item: str(item.get("value") or ""),
            lambda item: str(item.get("model_id") or ""),
        )
        suggestions: list[SlashCommandSuggestion] = []
        for ref in matches[:limit]:
            model_id = str(ref.get("model_id") or ref.get("value") or "")
            provider_id = ref.get("provider_id")
            value = str(ref.get("value") or model_id)
            badges: list[str] = []
            if provider_id and bool(ref.get("is_default_provider")):
                badges.append("default provider")
            if model_id == current_model and current_provider == provider_id:
                badges.insert(0, "current")
            suggestions.append(
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/model",
                    value=value,
                    label=value,
                    description=str(ref.get("provider_display_name") or provider_id or "") or None,
                    insert_text=f"/model {value}",
                    badges=badges,
                )
            )
        return suggestions

    async def _suggest_thinking_levels(
        self,
        session: SessionModel | None,
        partial: str,
        *,
        conversation: ConversationModel,
        agent: AgentDefinition,
        user_email: str | None,
        limit: int,
    ) -> list[SlashCommandSuggestion]:
        selection = resolve_runtime_selection(agent, session, conversation) if session else None
        current_model = selection.model if selection else None
        provider_id = selection.provider_id if selection else None
        try:
            if not current_model or not provider_id:
                current_model, provider_id = await self._providers.llm.resolve_model_target(
                    explicit_model=current_model,
                    explicit_provider_id=provider_id,
                    acting_user_email=user_email,
                )
            if current_model:
                model_info = await self._providers.llm.get_model_info(
                    current_model,
                    provider_id=provider_id,
                    acting_user_email=user_email,
                )
                available = list(model_info.reasoning_efforts or [])
            else:
                available = []
        except Exception:
            available = []
        levels = list(dict.fromkeys(["clear", "reset", "inherit", "default", *available]))
        current_effort = session.reasoning_effort_override if session is not None else None
        matches = [level for level in levels if _matches_suggestion(partial, level)]
        matches = _ranked(matches, partial, lambda item: item, lambda item: item)
        suggestions: list[SlashCommandSuggestion] = []
        for level in matches[:limit]:
            is_current = (current_effort is None and level == "clear") or level == current_effort
            description = (
                "Inherit profile or agent configuration"
                if level in {"clear", "reset", "inherit"}
                else "Use provider default; do not inherit an effort hint"
                if level == "default"
                else "Disable thinking"
                if level == "none"
                else "Set reasoning effort"
            )
            suggestions.append(
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/thinking",
                    value=level,
                    label=level,
                    description=description,
                    insert_text=f"/thinking {level}",
                    badges=["current"] if is_current else [],
                )
            )
        return suggestions

    def _suggest_profiles(
        self,
        conversation: ConversationModel,
        session: SessionModel | None,
        agent: AgentDefinition,
        partial: str,
        *,
        limit: int,
    ) -> list[SlashCommandSuggestion]:
        current = resolve_conversation_agent_profile(agent, session, conversation)
        profiles: list[tuple[str, str, bool]] = []
        if agent.agent_profiles:
            for profile_id, profile in sorted(agent.agent_profiles.items()):
                if not profile.enabled:
                    continue
                resolved_id = profile.profile_id or profile_id
                profiles.append((resolved_id, profile.description or "", False))
        else:
            profiles.append(
                ("default", "Synthetic profile derived from agent LLM configuration", True)
            )
        if agent.default_agent_profile_id and not any(
            item[0] == agent.default_agent_profile_id for item in profiles
        ):
            profiles.append((agent.default_agent_profile_id, "Default agent profile", True))
        matches = [item for item in profiles if _matches_suggestion(partial, item[0], item[1])]
        matches = _ranked(matches, partial, lambda item: item[0], lambda item: item[0])
        suggestions: list[SlashCommandSuggestion] = []
        for profile_id, description, is_default in matches[:limit]:
            badges: list[str] = []
            if profile_id == current.profile_id:
                badges.append("current")
            if is_default or profile_id == agent.default_agent_profile_id:
                badges.append("default")
            suggestions.append(
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/profile",
                    value=profile_id,
                    label=profile_id,
                    description=description or None,
                    insert_text=f"/profile {profile_id}",
                    badges=badges,
                )
            )
        return suggestions

    async def _suggest_skills(
        self,
        session: SessionModel | None,
        agent: AgentDefinition,
        user_email: str,
        partial: str,
        *,
        limit: int,
    ) -> list[SlashCommandSuggestion]:
        if self._session_factory is None:
            return []
        session_id = session.session_id if session is not None else None
        try:
            from cognis.tools.skills import resolve_skills_for_agent

            async with self._session_factory() as db_session:
                resolved = await resolve_skills_for_agent(
                    db_session,
                    agent,
                    owner_email=user_email,
                )
        except Exception:
            logger.debug("/skill suggestions: failed to resolve skills", exc_info=True)
            return []
        skills = [
            skill
            for skill in resolved.skills
            if _matches_suggestion(
                partial,
                getattr(skill, "skill_id", ""),
                getattr(skill, "name", ""),
                getattr(skill, "description", ""),
            )
        ]
        skills = _ranked(
            skills,
            partial,
            lambda item: getattr(item, "skill_id", ""),
            lambda item: getattr(item, "name", ""),
        )
        loaded_skill_ids = self._get_loaded_skill_ids(session_id) if session_id else set()
        activated_skill_ids = self._get_activated_skill_ids(session_id) if session_id else set()
        suggestions: list[SlashCommandSuggestion] = []
        for skill in skills[:limit]:
            skill_id = str(getattr(skill, "skill_id", ""))
            name = str(getattr(skill, "name", skill_id))
            badges: list[str] = []
            if skill_id in loaded_skill_ids:
                badges.append("loaded")
            if skill_id in activated_skill_ids:
                badges.append("active tools")
            suggestions.append(
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/skill",
                    value=skill_id,
                    label=name,
                    description=str(getattr(skill, "description", "") or "") or None,
                    insert_text=f"/skill {skill_id}",
                    badges=badges,
                )
            )
        return suggestions

    async def _suggest_executors(
        self,
        conversation: ConversationModel,
        agent: AgentDefinition,
        user_email: str,
        partial: str,
        *,
        limit: int,
    ) -> list[SlashCommandSuggestion]:
        pool = await self._resolve_executor_pool_for_command(agent, user_email)
        if pool is None:
            return []
        active_id = getattr(conversation, "active_executor_id", None)
        targets = [
            target
            for target in pool.all
            if _matches_suggestion(
                partial,
                getattr(target, "executor_id", ""),
                getattr(target, "description", ""),
                getattr(target, "executor_type", ""),
            )
        ]
        targets = _ranked(
            targets,
            partial,
            lambda item: getattr(item, "executor_id", ""),
            lambda item: getattr(item, "description", ""),
        )
        suggestions: list[SlashCommandSuggestion] = []
        for target in targets[:limit]:
            executor_id = str(getattr(target, "executor_id", ""))
            badges: list[str] = ["primary" if target.is_primary else "additional"]
            if executor_id == active_id:
                badges.insert(0, "active")
            state = getattr(target, "state", None)
            state_value = getattr(state, "value", str(state)) if state is not None else None
            if state_value:
                badges.append(str(state_value))
            executor_type = str(getattr(target, "executor_type", "") or "")
            description = str(getattr(target, "description", "") or "") or executor_type or None
            suggestions.append(
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/executor",
                    value=executor_id,
                    label=executor_id,
                    description=description,
                    insert_text=f"/executor {executor_id}",
                    badges=badges,
                )
            )
        return suggestions

    async def _current_model_target(
        self,
        session: SessionModel | None,
        *,
        conversation: ConversationModel,
        agent: AgentDefinition,
        user_email: str,
    ) -> tuple[str | None, str | None]:
        """Resolve the selected target, never a historical call or cache override."""
        if session is None:
            return None, None
        selection = resolve_runtime_selection(agent, session, conversation)
        if selection.model and selection.provider_id:
            return selection.model, selection.provider_id
        try:
            model, provider_id = await self._providers.llm.resolve_model_target(
                explicit_model=selection.model,
                explicit_provider_id=selection.provider_id,
                acting_user_email=session.user_email or user_email,
            )
            return model, provider_id
        except Exception:
            # Listing remains available when routing cannot resolve a target.
            # A missing provider is not a wildcard for provider-qualified models.
            return selection.model, selection.provider_id

    async def dispatch(
        self,
        command: str,
        *,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        user_email: str,
        has_active_turn: bool = False,
        has_busy_turn: bool | None = None,
        runtime_plan: RuntimeSelectionPlan | None = None,
        admission_lock_held: bool = False,
        side_thread_surface: bool = False,
    ) -> CommandResult | None:
        """Dispatch a slash command. Returns None if not a command.

        ``side_thread_surface`` is set only by transports that render side
        thread cards (web and app chat through the Chat v2 command route).
        """
        stripped = normalize_slash_command_message(command)
        if not stripped.startswith("/"):
            return None
        has_busy_turn = has_active_turn if has_busy_turn is None else has_busy_turn
        if is_side_thread_command(stripped):
            # Never takes the turn admission lock: it runs beside a busy turn.
            return await self._handle_btw(
                side_thread_question(stripped),
                conversation=conversation,
                user_email=user_email,
                surface=side_thread_surface,
            )
        if stripped == "/handoff" or stripped.startswith("/handoff "):
            if self._handoff_service is None:
                result = CommandResult(type="error", text="Handoff is not available.")
            else:
                await self._handoff_service.generate(
                    conversation, session, agent, focus=stripped[len("/handoff") :].strip()
                )
                result = CommandResult(type="handoff")
            return self._mark_command_result(result, "/handoff")
        if stripped == "/hook" or stripped.startswith("/hook "):
            if admission_lock_held:
                result = await self._handle_hook(
                    stripped[5:].strip(), conversation, session, user_email, has_busy_turn
                )
            else:
                async with self._hold_turn_admission_lock(conversation.conversation_id):
                    result = await self._handle_hook(
                        stripped[5:].strip(), conversation, session, user_email, has_busy_turn
                    )
            return self._mark_command_result(result, "/hook")
        if stripped == "/goal" or stripped.startswith("/goal "):
            return self._mark_command_result(
                await self._handle_goal(
                    stripped.removeprefix("/goal").strip(),
                    conversation=conversation,
                    user_email=user_email,
                ),
                "/goal",
            )
        if stripped == "/loop" or stripped.startswith("/loop "):
            return self._mark_command_result(
                await self._handle_loop(
                    stripped[len("/loop") :].strip(),
                    conversation=conversation,
                    user_email=user_email,
                ),
                "/loop",
            )
        if stripped == "/recap":
            if self._recap_service is None:
                return CommandResult(type="error", text="Recap is unavailable.")
            if await self._has_busy_turn(conversation.conversation_id, fallback=has_busy_turn):
                return CommandResult(type="error", text="Wait for the current turn to finish.")
            text = await self._recap_service.generate(
                conversation, session, agent_owner_email=agent.owner_email
            )
            return CommandResult(type="recap", text=text)
        if stripped == "/yolo" or stripped.startswith("/yolo "):
            option = stripped.removeprefix("/yolo").strip().lower()
            if option not in {"", "on", "off"}:
                return CommandResult(type="error", text="Usage: /yolo [on|off]")
            if admission_lock_held:
                return await self._handle_yolo(
                    conversation, session, option, has_busy_turn=has_busy_turn
                )
            async with self._hold_turn_admission_lock(conversation.conversation_id):
                return await self._handle_yolo(
                    conversation, session, option, has_busy_turn=has_busy_turn
                )

        # /compact or /summarize
        if stripped in ("/compact", "/summarize"):
            # Keep the admission boundary held through summary publication and
            # session rotation. A concurrent message then reloads the rotated
            # session before launch instead of starting on the retired session.
            async with self._hold_turn_admission_lock(conversation.conversation_id):
                if await self._has_busy_turn(conversation.conversation_id, fallback=has_busy_turn):
                    return CommandResult(
                        type="error",
                        text=(
                            "Cannot compact while a turn is active. "
                            "Wait for it to finish or cancel it."
                        ),
                        data={"code": "turn_active"},
                    )
                return await self._handle_compact(conversation, session, agent, user_email)

        # /new, /reset, /clear
        if stripped in ("/new", "/reset", "/clear"):
            # /new is the recovery escape hatch for both ephemeral web
            # conversations and sticky/channel conversations. The handler
            # cancels any active turn before creating a fresh conversation or
            # rotating the active session.
            return await self._handle_new(conversation, session, agent, user_email)

        # /fork [message]
        if stripped == "/fork" or stripped.startswith("/fork "):
            fork_message = stripped.removeprefix("/fork").strip() or None
            active_turn_checkpoint: dict[str, str | None] | None = None
            if has_busy_turn:
                checkpoint_getter = (
                    getattr(self._turn_scheduler, "active_turn_checkpoint", None)
                    if self._turn_scheduler is not None
                    else None
                )
                if checkpoint_getter is not None:
                    active_turn_checkpoint = checkpoint_getter(conversation.conversation_id)
                if not active_turn_checkpoint or not active_turn_checkpoint.get("turn_id"):
                    return CommandResult(
                        type="error",
                        text=(
                            "Cannot fork while the active turn checkpoint is unavailable. "
                            "Wait for the turn to finish or cancel it."
                        ),
                        data={"code": "active_turn_checkpoint_unavailable"},
                    )
            return await self._handle_fork(
                conversation,
                session,
                agent,
                user_email,
                fork_message=fork_message,
                active_turn_checkpoint=active_turn_checkpoint,
            )

        # /undo and /redo rebase visible history within the same conversation.
        if stripped == "/undo":
            if has_busy_turn:
                return CommandResult(
                    type="error",
                    text="Cannot undo while a turn is active. Wait for it to finish or cancel it.",
                    data={"code": "turn_active"},
                )
            return await self._handle_undo(conversation, session, agent)
        if stripped == "/redo":
            if has_busy_turn:
                return CommandResult(
                    type="error",
                    text="Cannot redo while a turn is active. Wait for it to finish or cancel it.",
                    data={"code": "turn_active"},
                )
            return await self._handle_redo(conversation, session)

        # /context
        if stripped == "/context":
            return await self._handle_context(session)

        # /benchmark [quick|full]
        if stripped == "/benchmark" or stripped.startswith("/benchmark "):
            benchmark_mode = stripped.removeprefix("/benchmark").strip() or "quick"
            return self._handle_benchmark(session, benchmark_mode)

        # /plan, /build, /default persistent chat mode switches. One-shot
        # forms with trailing text are parsed by turn submission.
        if stripped in ("/plan", "/build", "/default"):
            mode: ChatMode = cast(ChatMode, stripped[1:])
            return await self._handle_chat_mode(conversation, mode)
        if stripped.startswith(("/plan ", "/build ", "/default ")):
            return None

        # /info
        if stripped == "/info":
            return await self._handle_info(
                conversation,
                session,
                agent,
                has_active_turn=has_active_turn,
                has_busy_turn=has_busy_turn,
            )

        # /model [name]
        if stripped == "/model" or stripped.startswith("/model "):
            arg = stripped[6:].strip() if len(stripped) > 6 else ""
            return self._mark_command_result(
                await self._handle_model(
                    conversation,
                    session,
                    agent,
                    arg,
                    user_email=user_email,
                    runtime_plan=runtime_plan,
                ),
                "/model",
            )

        # /thinking [level]
        if stripped == "/thinking" or stripped.startswith("/thinking "):
            arg = stripped[9:].strip() if len(stripped) > 9 else ""
            return self._mark_command_result(
                await self._handle_thinking(
                    conversation,
                    session,
                    agent,
                    arg,
                    user_email=user_email,
                    runtime_plan=runtime_plan,
                ),
                "/thinking",
            )

        # /fast [on|off|default]
        if stripped == "/fast" or stripped.startswith("/fast "):
            arg = stripped[len("/fast") :].strip()
            return self._mark_command_result(
                await self._handle_fast(
                    conversation,
                    session,
                    agent,
                    arg,
                    user_email=user_email,
                    runtime_plan=runtime_plan,
                ),
                "/fast",
            )

        # /profile [agent_profile_id]
        if stripped == "/profile" or stripped.startswith("/profile "):
            arg = stripped[len("/profile") :].strip() if len(stripped) > len("/profile") else ""
            return self._mark_command_result(
                await self._handle_profile(
                    conversation, session, agent, arg, runtime_plan=runtime_plan
                ),
                "/profile",
            )

        # /skill [skill name or id]
        if stripped == "/skill" or stripped.startswith("/skill "):
            arg = stripped[len("/skill") :].strip() if len(stripped) > len("/skill") else ""
            return await self._handle_skill(session, agent, user_email, arg)

        # /lsp
        if stripped == "/lsp":
            return await self._handle_lsp(user_email=user_email)

        # /project [name|id|none]
        if stripped == "/project" or stripped.startswith("/project "):
            return await self._handle_project(
                conversation=conversation,
                user_email=user_email,
                argument=stripped[len("/project") :].strip(),
            )

        # /executor [executor_id]
        if stripped == "/executor" or stripped.startswith("/executor "):
            arg = stripped[len("/executor") :].strip() or ""
            return await self._handle_executor(
                conversation=conversation,
                agent=agent,
                user_email=user_email,
                executor_id=arg or None,
            )

        # /help
        if stripped == "/help":
            return self._handle_help()

        # /task, /research, /implement, /delegate <description>
        if stripped in ("/task", "/research", "/implement", "/delegate") or stripped.startswith(
            ("/task ", "/research ", "/implement ", "/delegate ")
        ):
            command_name, _, description = stripped.partition(" ")
            return await self._handle_task_command(
                command_name=command_name,
                description=description.strip(),
                conversation=conversation,
                session=session,
                agent=agent,
                user_email=user_email,
            )

        # An explicit UUID or --id selects one action; other text stays a note.
        if stripped in ("/approve", "/deny") or stripped.startswith(("/approve ", "/deny ")):
            is_approve = stripped.startswith("/approve")
            cmd_word = "/approve" if is_approve else "/deny"
            argument = stripped[len(cmd_word) :].strip()
            target_id = None
            note = argument or None
            first, _, rest = argument.partition(" ")
            if first == "--id":
                target_id, _, remaining = rest.strip().partition(" ")
                if not target_id:
                    return CommandResult(
                        type="error", text=f"Usage: {cmd_word} --id <approval-id> [note]"
                    )
                note = remaining.strip() or None
            elif re.fullmatch(
                r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                first,
            ):
                target_id = first.lower()
                note = rest.strip() or None
            return await self._handle_approve_deny(
                conversation, is_approve, note, user_email, target_id=target_id
            )

        # /retry [note]
        if stripped == "/retry" or stripped.startswith("/retry "):
            note = stripped[len("/retry") :].strip() or None
            return await self._handle_gate_resolution(conversation, "retry", note, user_email)

        # /continue [note]
        if stripped == "/continue" or stripped.startswith("/continue "):
            note = stripped[len("/continue") :].strip() or None
            return await self._handle_gate_resolution(conversation, "continue", note, user_email)

        # /stop or /cancel [note]
        if stripped == "/stop" or stripped.startswith("/stop "):
            return await self._handle_stop(conversation, user_email=user_email)
        if stripped == "/cancel" or stripped.startswith("/cancel "):
            note = stripped[len("/cancel") :].strip() or None
            gate_result = await self._handle_gate_resolution(
                conversation, "cancel", note, user_email, allow_missing=True
            )
            if gate_result is not None:
                return gate_result
            return await self._handle_stop(conversation, user_email=user_email)

        # Not a recognized command
        return None

    @staticmethod
    def _mark_command_result(result: CommandResult, command: str) -> CommandResult:
        """Annotate visible command feedback with the slash command that produced it."""

        if result.type == "system_message":
            result.data.setdefault("command", command)
        return result

    # ------------------------------------------------------------------
    # Command handlers
    # ------------------------------------------------------------------

    async def _handle_compact(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        user_email: str | None = None,
    ) -> CommandResult:
        """Handle /compact or /summarize."""
        conversation_id = conversation.conversation_id

        lock_session_id = session.session_id
        for _attempt in range(3):
            async with self._hold_session_lock(lock_session_id):
                runtime = await self._reload_runtime_if_available(conversation_id)
                if runtime is not None:
                    conversation, session, agent, _bootstrap_wait = runtime
                if session.session_id != lock_session_id:
                    lock_session_id = session.session_id
                    continue

                compaction_id = f"compact_{uuid.uuid4().hex[:12]}"
                await self._publish_compaction_event(
                    EventType.SESSION_COMPACTION_STARTED,
                    {
                        "conversation_id": conversation_id,
                        "session_id": session.session_id,
                        "trigger": "manual",
                        "status": "running",
                        "reason": "manual_request",
                        "compaction_id": compaction_id,
                    },
                    session=session,
                )
                try:
                    agent_loop = self._agent_loop()
                    runtime_factory = self._skill_runtime_factory
                    instruction = live_compaction_instruction(
                        trigger="manual",
                        long_lived_chat=is_long_lived_chat_context(
                            getattr(conversation, "context", None)
                        ),
                    )

                    # Between turns there is no live request: the conversation's
                    # request is prepared the way its next turn would send it.
                    async def prepare(
                        agent_loop: Any = agent_loop,
                        runtime_factory: Any = runtime_factory,
                        conversation: ConversationModel = conversation,
                        session: SessionModel = session,
                        agent: AgentDefinition = agent,
                        instruction: str = instruction,
                    ) -> AuxiliaryInference:
                        if agent_loop is None or runtime_factory is None:
                            raise RuntimeError("Compaction needs the agent loop and step runtime")
                        return await prepare_detached_inference(
                            agent_loop=agent_loop,
                            runtime_factory=runtime_factory,
                            conversation=conversation,
                            session=session,
                            agent=agent,
                            snapshot=await self._session_cache.acquire_context_snapshot(session),
                            instruction=instruction,
                        )

                    compaction_result = await self._compaction_strategy.compact(
                        session,
                        prepare_summary_request=detached_summary_request(
                            providers=self._providers, prepare=prepare, session=session
                        ),
                        trigger="manual",
                        compaction_id=compaction_id,
                    )
                except asyncio.CancelledError:
                    try:
                        await self._publish_compaction_event(
                            EventType.SESSION_COMPACTION_FINISHED,
                            {
                                "conversation_id": conversation_id,
                                "session_id": session.session_id,
                                "trigger": "manual",
                                "status": "failed",
                                "reason": "cancelled",
                                "compaction_id": compaction_id,
                            },
                            session=session,
                        )
                    except Exception:
                        logger.warning(
                            "Failed to record cancelled manual compaction", exc_info=True
                        )
                    raise
                except Exception:
                    await self._publish_compaction_event(
                        EventType.SESSION_COMPACTION_FINISHED,
                        {
                            "conversation_id": conversation_id,
                            "session_id": session.session_id,
                            "trigger": "manual",
                            "status": "failed",
                            "reason": "compaction_failed",
                            "compaction_id": compaction_id,
                        },
                        session=session,
                    )
                    logger.exception(
                        "Command /compact failed",
                        extra={"extra_data": {"session_id": session.session_id}},
                    )
                    return CommandResult(
                        type="error",
                        text="Compaction failed. Try again or continue chatting.",
                        data={"code": "compaction_failed"},
                    )

                if not compaction_result.compacted or compaction_result.events_compacted <= 0:
                    await self._publish_compaction_event(
                        EventType.SESSION_COMPACTION_FINISHED,
                        {
                            "conversation_id": conversation_id,
                            "session_id": session.session_id,
                            "trigger": "manual",
                            "status": "skipped",
                            "reason": "not_enough_history",
                            "compaction_id": compaction_id,
                        },
                        session=session,
                    )
                    if compaction_result.method == "llm_failed":
                        return CommandResult(
                            type="error",
                            text=(
                                "Compaction requires the LLM and the request failed. "
                                "Please try again, or use /new to start a fresh conversation."
                            ),
                            data={"code": "compaction_llm_failed"},
                        )
                    return CommandResult(
                        type="system_message",
                        text="Not enough conversation history to compact.",
                    )

                try:
                    new_session = await self._session_manager.rotate_session(
                        conversation_id=conversation_id,
                        current_session=session,
                        intention="Continued conversation",
                        completion_reason="compacted",
                        transition=SessionTransition.COMPACT,
                        compaction_summary=compaction_result.summary,
                        compaction_summary_event_data={
                            "method": compaction_result.method,
                            "turns_compacted": compaction_result.turns_compacted,
                            "events_compacted": compaction_result.events_compacted,
                            "trigger": "manual",
                            "status": "compacted",
                            "tokens_before": getattr(compaction_result, "tokens_before", None),
                            "tokens_after": getattr(compaction_result, "tokens_after", None),
                            "reason": getattr(compaction_result, "reason", None),
                            "compaction_id": compaction_id,
                        },
                        tail_events=getattr(compaction_result, "preserved_tail_events", None),
                    )
                    if compaction_result.summary:
                        await self._session_cache.refresh(new_session)
                except Exception:
                    await self._publish_compaction_event(
                        EventType.SESSION_COMPACTION_FINISHED,
                        {
                            "conversation_id": conversation_id,
                            "session_id": session.session_id,
                            "trigger": "manual",
                            "status": "failed",
                            "reason": "rotation_failed",
                            "compaction_id": compaction_id,
                        },
                        session=session,
                    )
                    logger.exception(
                        "Command /compact rotation failed",
                        extra={"extra_data": {"session_id": session.session_id}},
                    )
                    return CommandResult(
                        type="error",
                        text=(
                            "Compaction succeeded, but session rotation failed. "
                            "Try again or continue chatting."
                        ),
                        data={"code": "compaction_rotation_failed"},
                    )

                summary_preview = (compaction_result.summary or "")[:500]
                await self._publish_compaction_event(
                    EventType.SESSION_COMPACTED,
                    {
                        "conversation_id": conversation_id,
                        "session_id": new_session.session_id,
                        "previous_session_id": session.session_id,
                        "summary_preview": summary_preview,
                        "method": compaction_result.method,
                        "compaction_id": compaction_id,
                        "turns_compacted": compaction_result.turns_compacted,
                        "events_compacted": compaction_result.events_compacted,
                        "trigger": "manual",
                        "status": "compacted",
                    },
                )
                return CommandResult(
                    type="session_compacted",
                    text="Conversation history compacted.",
                    data={
                        "conversation_id": conversation_id,
                        "session_id": new_session.session_id,
                        "previous_session_id": session.session_id,
                        "summary_preview": summary_preview,
                        "method": compaction_result.method,
                        "turns_compacted": compaction_result.turns_compacted,
                        "events_compacted": compaction_result.events_compacted,
                    },
                )

        return CommandResult(
            type="error",
            text="Compaction could not acquire a stable active session. Try again.",
            data={"code": "compaction_session_changed"},
        )

    async def _handle_new(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        user_email: str,
    ) -> CommandResult:
        """Handle /new, /reset, or /clear."""
        conversation_id = conversation.conversation_id
        context_type = str(conversation.context.type or "").strip().lower()
        is_sticky = is_agent_direct_context(
            context_type,
            conversation.context.platform_data,
        ) or is_channel_context_type(context_type)

        if self._turn_scheduler is not None:
            await self._turn_scheduler.cancel_turn(conversation_id)

        if not is_sticky:
            # Ephemeral context: create a new conversation entirely.
            try:
                (
                    new_conversation,
                    new_session,
                ) = await self._session_manager.create_conversation_with_root_session(
                    user_email=user_email,
                    agent_id=agent.agent_id,
                    context=ConversationContext(
                        type=conversation.context.type,
                        ref=conversation.context.ref,
                        platform_data=_without_execution_paths(
                            conversation.context.platform_data,
                        ),
                        memory_labels=dict(conversation.context.memory_labels),
                    ),
                    intention=f"New conversation with {agent.name}",
                )
            except Exception:
                logger.exception("Command /new failed to create conversation")
                return CommandResult(
                    type="error",
                    text="Could not create a new conversation.",
                    data={"code": "creation_failed"},
                )

            # Mark old session completed
            await self._session_manager.mark_completed(
                session.session_id,
                result_summary="User started new conversation",
                completion_reason="user_reset",
            )

            return CommandResult(
                type="conversation_created",
                data={
                    "conversation_id": new_conversation.conversation_id,
                    "old_conversation_id": conversation_id,
                },
            )
        else:
            await self._cancel_direct_input_pauses(
                conversation_id,
                user_email=user_email,
                reason="user_reset",
            )
            # Sticky/channel-bound context: create a new root session within
            # the same conversation so older sessions remain linked read-only
            # history.
            try:
                new_session = await self._session_manager.rotate_session(
                    conversation_id=conversation_id,
                    current_session=session,
                    intention=f"Conversation with {agent.name}",
                    completion_reason="user_reset",
                    transition=SessionTransition.RESET,
                )
                await self._clear_conversation_execution_paths(conversation)
                if self._session_factory is not None:
                    async with self._session_factory() as db_session:
                        from cognis.store import queries as store_queries

                        await store_queries.reset_conversation_active_executor(
                            db_session, conversation_id
                        )
                        await db_session.commit()
            except Exception:
                logger.exception("Command /new failed to rotate session")
                return CommandResult(
                    type="error",
                    text="Could not create a new session.",
                    data={"code": "creation_failed"},
                )

            return CommandResult(
                type="session_reset",
                text=(
                    "Started a fresh session. Executor selection will be resolved again "
                    "from the agent's primary executor pool."
                ),
                data={
                    "conversation_id": conversation_id,
                    "session_id": new_session.session_id,
                    "previous_session_id": session.session_id,
                },
            )

    async def _handle_fork(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        user_email: str,
        *,
        fork_message: str | None = None,
        active_turn_checkpoint: dict[str, str | None] | None = None,
    ) -> CommandResult:
        """Handle /fork and optionally start a user turn in the fork."""

        if fork_message is not None and self._turn_scheduler is None:
            return CommandResult(
                type="error",
                text="Cannot fork with a message because turn scheduling is unavailable.",
                data={"code": "turn_scheduler_unavailable"},
            )

        try:
            fork_kwargs = {
                "source_session": session,
                "source_conversation": conversation,
                "agent": agent,
                "user_email": user_email,
                "title": f"Fork: {conversation.title}" if conversation.title else "Forked chat",
                "intention": f"Forked conversation with {agent.name}",
                "snapshot_extras": {"trigger": "user_command:/fork"},
            }
            if active_turn_checkpoint is not None:
                fork_from_checkpoint = getattr(
                    self._session_manager,
                    "fork_active_turn_checkpoint_into_new_conversation",
                    None,
                )
                if fork_from_checkpoint is not None:
                    fork_kwargs["active_turn_id"] = active_turn_checkpoint.get("turn_id")
                    (
                        new_conversation,
                        new_session,
                        copied,
                    ) = await fork_from_checkpoint(**fork_kwargs)
                else:
                    (
                        new_conversation,
                        new_session,
                        copied,
                    ) = await self._session_manager.fork_into_new_conversation(**fork_kwargs)
            else:
                (
                    new_conversation,
                    new_session,
                    copied,
                ) = await self._session_manager.fork_into_new_conversation(**fork_kwargs)
        except Exception:
            logger.exception(
                "Command /fork failed",
                extra={"extra_data": {"session_id": session.session_id}},
            )
            return CommandResult(
                type="error",
                text="Could not fork this conversation.",
                data={"code": "fork_failed"},
            )

        if not copied:
            await self._session_manager.mark_failed(
                new_session.session_id,
                result_summary="Fork copy failed",
            )
            from cognis.store.queries import set_conversation_status

            async with self._session_factory() as db_session:
                await set_conversation_status(
                    db_session,
                    new_conversation.conversation_id,
                    "archived",
                )
                await db_session.commit()
            return CommandResult(
                type="error",
                text="Could not copy this conversation into a fork.",
                data={"code": "fork_copy_failed"},
            )

        data: dict[str, Any] = {
            "code": "fork_created",
            "conversation_id": new_conversation.conversation_id,
            "session_id": new_session.session_id,
            "old_conversation_id": conversation.conversation_id,
            "previous_conversation_id": conversation.conversation_id,
            "previous_session_id": session.session_id,
            "copied": copied,
        }
        if active_turn_checkpoint is not None:
            data["checkpoint"] = "last_completed_turn"
            if active_turn_checkpoint.get("turn_id"):
                data["excluded_active_turn_id"] = active_turn_checkpoint["turn_id"]
        text = (
            "Conversation forked from the last completed turn."
            if active_turn_checkpoint is not None
            else "Conversation forked."
        )

        turn_scheduler = self._turn_scheduler
        if fork_message is not None and turn_scheduler is not None:
            turn_error = await turn_scheduler.submit_turn(
                new_conversation.conversation_id,
                fork_message,
                user_email=user_email,
                admission_origin=None,
            )
            data["initial_message_submitted"] = turn_error is None
            if turn_error is not None:
                data["initial_message_error"] = {
                    "code": turn_error.code,
                    "message": turn_error.message,
                    "recoverable": turn_error.recoverable,
                }
                text = (
                    "Conversation forked, but the follow-up message could not be started: "
                    f"{turn_error.message}"
                )
            else:
                text = (
                    "Conversation forked from the last completed turn and started with your message."
                    if active_turn_checkpoint is not None
                    else "Conversation forked and started with your message."
                )

        return CommandResult(
            type="conversation_created",
            text=text,
            data=data,
        )

    async def _handle_undo(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
    ) -> CommandResult:
        """Handle /undo."""

        try:
            result = await self._session_manager.undo_last_turn(
                conversation=conversation,
                current_session=session,
                is_slash_command_message=is_system_slash_command_message,
                intention=f"Undo conversation with {agent.name}",
            )
        except Exception:
            logger.exception(
                "Command /undo failed",
                extra={"extra_data": {"session_id": session.session_id}},
            )
            return CommandResult(
                type="error",
                text="Could not undo the last turn.",
                data={"code": "undo_failed"},
            )
        if result is None:
            return CommandResult(type="system_message", text="Nothing to undo.")
        return self._history_rebased_result(result)

    async def _handle_redo(
        self,
        conversation: ConversationModel,
        session: SessionModel,
    ) -> CommandResult:
        """Handle /redo."""

        try:
            result = await self._session_manager.redo_last_undo(
                conversation=conversation,
                current_session=session,
            )
        except Exception:
            logger.exception(
                "Command /redo failed",
                extra={"extra_data": {"session_id": session.session_id}},
            )
            return CommandResult(
                type="error",
                text="Could not redo the last undone turn.",
                data={"code": "redo_failed"},
            )
        if result is None:
            return CommandResult(type="system_message", text="Nothing to redo.")
        return self._history_rebased_result(result)

    @staticmethod
    def _history_rebased_result(result: Any) -> CommandResult:
        return CommandResult(
            type="history_rebased",
            text=result.message,
            data={
                "conversation_id": result.session.conversation_id,
                "session_id": result.session.session_id,
                "previous_session_id": result.previous_session.session_id,
                "operation": result.operation,
                "undo_available": result.undo_available,
                "redo_available": result.redo_available,
            },
        )

    async def _clear_conversation_execution_paths(self, conversation: ConversationModel) -> None:
        """Remove persisted execution paths from one conversation context."""

        updated_platform_data = _without_execution_paths(conversation.context.platform_data)
        if updated_platform_data == conversation.context.platform_data:
            return

        conversation.context.platform_data = updated_platform_data
        if self._session_factory is None:
            return

        async with self._session_factory() as db_session:
            try:
                # Remove only these keys from the current row; the command's
                # snapshot may predate other context changes (for example /goal).
                await _merge_current_context_data(
                    db_session,
                    conversation.conversation_id,
                    remove=_EXECUTION_PATH_CONTEXT_KEYS,
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                logger.debug(
                    "Command /new failed to clear conversation execution paths",
                    extra={"extra_data": {"conversation_id": conversation.conversation_id}},
                    exc_info=True,
                )

    async def _handle_task_command(
        self,
        *,
        command_name: str,
        description: str,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        user_email: str,
    ) -> CommandResult:
        """Create a workflow task from an explicit task slash command."""

        if not description:
            return CommandResult(
                type="error",
                text=f"Usage: {command_name} <task description>",
                data={"code": "missing_task_description", "command": command_name},
            )

        task_queue = self._task_queue
        if task_queue is None:
            return CommandResult(
                type="error",
                text="Task queue is not available.",
                data={"code": "task_queue_unavailable", "command": command_name},
            )

        platform_data = conversation.context.platform_data or {}
        workflow_id = self._workflow_hint_for_task_command(command_name)
        task = await task_queue.submit(
            created_by=user_email,
            agent_id=agent.agent_id,
            title=description[:80],
            description=description,
            created_by_agent_id=agent.agent_id,
            source_type="chat",
            source_ref=conversation.conversation_id,
            source_session_id=session.session_id,
            delivery=TaskDelivery(mode="same_conversation"),
            workflow_id=workflow_id,
            project_id=conversation.project_id,
            workspace_root=platform_data.get("workspace_root"),
            working_directory=platform_data.get("working_directory"),
            status="queued",
        )
        return CommandResult(
            type="queued",
            text="Working on that in the background.",
            data={
                "code": "task_created",
                "task_id": task.task_id,
                "command": command_name,
            },
        )

    @staticmethod
    def _workflow_hint_for_task_command(command_name: str) -> str | None:
        if command_name == "/research":
            return "system:research"
        if command_name == "/implement":
            return "system:software-development"
        return None

    async def _handle_yolo(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        option: str,
        *,
        has_busy_turn: bool,
    ) -> CommandResult:
        if await self._has_busy_turn(conversation.conversation_id, fallback=has_busy_turn):
            return CommandResult(
                type="error",
                text="Cannot change outcome policy while a turn is active.",
                data={"code": "turn_active"},
            )
        try:
            await self._session_manager.set_conversation_yolo(
                conversation, session, enabled=option != "off"
            )
        except Exception:
            logger.exception(
                "Could not synchronize Intaris outcome policy",
                extra={"extra_data": {"conversation_id": conversation.conversation_id}},
            )
            return CommandResult(
                type="error",
                text="Outcome policy could not be synchronized with Intaris; no change was confirmed.",
                data={"code": "outcome_policy_sync_failed"},
            )
        return self._mark_command_result(
            CommandResult(
                type="system_message",
                text=(
                    "DANGER: Yolo mode is active for this conversation. Intaris still evaluates "
                    "and audits calls, but policy may allow denied calls. Use /yolo off to reset."
                    if option != "off"
                    else "Yolo mode is off for this conversation."
                ),
                data={"maximum_outcome_override": "approve" if option != "off" else None},
            ),
            "/yolo",
        )

    async def _handle_chat_mode(
        self,
        conversation: ConversationModel,
        mode: ChatMode,
    ) -> CommandResult:
        """Persist a conversation-level chat-mode override."""

        updated_platform_data = dict(conversation.context.platform_data or {})
        if mode == "default":
            updated_platform_data.pop(CHAT_MODE_CONTEXT_KEY, None)
        else:
            updated_platform_data[CHAT_MODE_CONTEXT_KEY] = mode
        conversation.context.platform_data = updated_platform_data

        if self._session_factory is not None:
            async with self._session_factory() as db_session:
                try:
                    # Change only the chat-mode key on the current row.
                    await _merge_current_context_data(
                        db_session,
                        conversation.conversation_id,
                        set_values={} if mode == "default" else {CHAT_MODE_CONTEXT_KEY: mode},
                        remove=(CHAT_MODE_CONTEXT_KEY,) if mode == "default" else (),
                    )
                    await db_session.commit()
                except Exception:
                    await db_session.rollback()
                    logger.exception(
                        "Command chat-mode update failed",
                        extra={"extra_data": {"conversation_id": conversation.conversation_id}},
                    )
                    return CommandResult(
                        type="error",
                        text="Could not update chat mode.",
                        data={"code": "chat_mode_update_failed"},
                    )

        return CommandResult(
            type="system_message",
            text=chat_mode_system_message(mode),
            data={
                "chat_mode": mode,
                "chat_mode_source": "conversation_override"
                if mode != "default"
                else "system_default",
            },
        )

    async def _handle_context(self, session: SessionModel) -> CommandResult:
        """Handle /context — display context window usage."""
        usage = self._session_cache.get_context_usage(session.session_id)

        if usage is None:
            return CommandResult(
                type="system_message",
                text="Context usage: no data yet (send a message first).",
            )

        lines = [f"Model: {usage['model']}"]
        model_info = await self._get_context_usage_model_info(usage)
        if model_info is not None:
            lines.append(f"Model context window: {model_info.context_window:,} tokens")
        self._append_context_usage_lines(lines, usage)
        return CommandResult(type="system_message", text="\n".join(lines))

    def _handle_benchmark(self, session: SessionModel, mode: str) -> CommandResult:
        """Expose the benchmark contract without bypassing normal accounting."""

        if mode not in {"quick", "full"}:
            return CommandResult(
                type="error",
                text="Usage: /benchmark [quick|full]",
                data={"code": "benchmark_invalid_mode", "mode": mode},
            )
        performance = (
            self._session_cache.get_last_generation_performance(session.session_id)
            if hasattr(self._session_cache, "get_last_generation_performance")
            else None
        )
        usage = self._session_cache.get_context_usage(session.session_id) or {}
        target = performance or {}
        model = target.get("model") or usage.get("model")
        executor = target.get("executor_name") or target.get("executor_id")
        context = target.get("configured_context_tokens") or usage.get("max_context_tokens")
        target_text = ", ".join(
            part
            for part in (
                f"model {model}" if model else None,
                f"executor {executor}" if executor else None,
                f"context {context:,} tokens" if isinstance(context, int) else None,
            )
            if part is not None
        )
        return CommandResult(
            type="error",
            text=(
                f"The {mode} benchmark is not available yet"
                f"{f' for {target_text}' if target_text else ''}. "
                "Cognis will not call the provider outside normal generation accounting. "
                "It requires a bounded local-runtime benchmark operation; use /info for "
                "the latest measured generation."
            ),
            data={
                "code": "benchmark_runtime_operation_unavailable",
                "mode": mode,
                "model": model,
                "executor_id": target.get("executor_id"),
                "executor_name": target.get("executor_name"),
                "configured_context_tokens": context,
            },
        )

    async def _handle_info(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        *,
        has_active_turn: bool = False,
        has_busy_turn: bool | None = None,
    ) -> CommandResult:
        """Handle /info — display session details and statistics."""
        from cognis.core.session import _to_session_model
        from cognis.store.queries import get_session_row, list_child_sessions

        current_session = session
        child_sessions: list[SessionModel] = []
        if self._session_factory is not None:
            async with self._session_factory() as db_session:
                session_row = await get_session_row(db_session, session.session_id)
                if session_row is not None:
                    current_session = _to_session_model(session_row)
                child_rows = await list_child_sessions(db_session, session.session_id)
                child_sessions = [_to_session_model(row) for row in child_rows]

        lines: list[str] = []

        if has_active_turn:
            display_status = "running"
        elif has_busy_turn:
            display_status = "settling"
        else:
            display_status = current_session.status
        lines.append(f"Session: {current_session.session_id}")
        lines.append(f"Agent: {current_session.agent_id}")
        lines.append(f"Status: {display_status}")
        lines.append(f"Session lifecycle: {current_session.status}")
        self._append_session_metadata(lines, current_session)

        # Selected runtime describes the next turn. Usage and generation data
        # describe completed provider calls and must remain visibly separate.
        runtime_selection = resolve_runtime_selection(agent, current_session, conversation)
        selected_model = runtime_selection.model or "provider default"
        if runtime_selection.provider_id and runtime_selection.model:
            selected_model = f"{runtime_selection.provider_id}/{runtime_selection.model}"
        lines.append(
            f"Selected model: {selected_model} ({runtime_selection.model_source.replace('_', ' ')})"
        )
        lines.append(
            "Selected thinking effort: "
            f"{runtime_selection.reasoning_effort or 'inherit routing/provider configuration'} "
            f"({runtime_selection.reasoning_effort_source})"
        )
        lines.append(
            f"Selected profile: {runtime_selection.profile_id} ({runtime_selection.profile_source})"
        )
        usage = self._session_cache.get_context_usage(current_session.session_id)
        if usage:
            lines.append(f"Last context model: {usage['model']}")
            model_info = await self._get_context_usage_model_info(usage)
            if model_info is not None:
                lines.append(f"Model context window: {model_info.context_window:,} tokens")
            provider_id = usage.get("provider_id")
            llm_provider = getattr(self._providers, "llm", None)
            has_drift = getattr(llm_provider, "has_hosted_instruction_drift", None)
            drift_reason_getter = getattr(llm_provider, "hosted_instruction_drift_reason", None)
            if (
                isinstance(provider_id, str)
                and provider_id
                and callable(has_drift)
                and has_drift(provider_id, usage["model"])
            ):
                drift_reason = (
                    drift_reason_getter(provider_id, usage["model"])
                    if callable(drift_reason_getter)
                    else None
                )
                detail = (
                    f" ({drift_reason})" if isinstance(drift_reason, str) and drift_reason else ""
                )
                lines.append(f"LLM diagnostics: provider reported hosted instruction drift{detail}")
            self._append_context_usage_lines(lines, usage)
        performance = (
            self._session_cache.get_last_generation_performance(current_session.session_id)
            if hasattr(self._session_cache, "get_last_generation_performance")
            else None
        )
        if performance:
            lines.append("Last generation:")
            model_detail = str(performance.get("model") or "unknown")
            if performance.get("quantization"):
                model_detail += f" ({performance['quantization']})"
            lines.append(f"  Model: {model_detail}")
            lines.append(
                "  Runtime: "
                + str(performance.get("runtime") or "local")
                + (
                    f" on {performance.get('executor_name') or performance.get('executor_id')}"
                    if performance.get("executor_name") or performance.get("executor_id")
                    else ""
                )
            )
            if performance.get("configured_context_tokens") is not None:
                lines.append(
                    f"  Configured context: {performance['configured_context_tokens']:,} tokens"
                )
            if performance.get("prompt_tokens_per_second") is not None:
                lines.append(
                    f"  Prompt processing: {performance['prompt_tokens_per_second']:.1f} tok/s (pp)"
                )
            if performance.get("generation_tokens_per_second") is not None:
                lines.append(
                    f"  Generation: {performance['generation_tokens_per_second']:.1f} tok/s (tg)"
                )
            if performance.get("time_to_first_token_seconds") is not None:
                lines.append(
                    f"  First token: {performance['time_to_first_token_seconds']:.2f}s (TTFT)"
                )
            if performance.get("load_duration_seconds") is not None:
                lines.append(f"  Load: {performance['load_duration_seconds']:.2f}s")
            if performance.get("total_duration_seconds") is not None:
                lines.append(f"  Total: {performance['total_duration_seconds']:.2f}s")
            if performance.get("processor") or performance.get("gpu_residency"):
                hardware = " · ".join(
                    part
                    for part in (
                        f"processor {performance['processor']}"
                        if performance.get("processor")
                        else None,
                        f"GPU residency {performance['gpu_residency']}"
                        if performance.get("gpu_residency")
                        else None,
                    )
                    if part is not None
                )
                lines.append(f"  Hardware: {hardware}")
            if performance.get("digest"):
                lines.append(f"  Digest: {performance['digest']}")
            lines.append(f"  Measured: {performance['measured_at']}")
        tool_runtime = self._session_cache.get_tool_runtime_info(current_session.session_id)
        if tool_runtime:
            executor_id = tool_runtime.get("executor_id")
            executor_type = tool_runtime.get("executor_type")
            if isinstance(executor_id, str) and executor_id:
                if isinstance(executor_type, str) and executor_type:
                    lines.append(f"Executor: {executor_id} ({executor_type})")
                else:
                    lines.append(f"Executor: {executor_id}")
            runtime_source = tool_runtime.get("runtime_source")
            if isinstance(runtime_source, str) and runtime_source:
                lines.append(f"Runtime source: {runtime_source}")
            environment = tool_runtime.get("environment")
            if isinstance(environment, dict):
                home = environment.get("home")
                cwd = environment.get("cwd")
                if isinstance(home, str) and home:
                    lines.append(f"Executor home: {home}")
                if isinstance(cwd, str) and cwd:
                    lines.append(f"Executor cwd: {cwd}")
            strategy = tool_runtime.get("strategy")
            if isinstance(strategy, str) and strategy:
                lines.append(f"Tool exposure mode: {strategy}")
            llm_api = tool_runtime.get("llm_api")
            if isinstance(llm_api, str) and llm_api:
                lines.append(f"LLM API: {llm_api}")
            discovery_mode = tool_runtime.get("discovery_mode")
            if isinstance(discovery_mode, str) and discovery_mode:
                lines.append(f"Tool discovery: {discovery_mode}")
            step_profile_id = tool_runtime.get("step_profile_id")
            step_profile_mode = tool_runtime.get("step_profile_mode")
            if isinstance(step_profile_id, str) and step_profile_id:
                if isinstance(step_profile_mode, str) and step_profile_mode:
                    lines.append(f"Step profile: {step_profile_id} ({step_profile_mode})")
                else:
                    lines.append(f"Step profile: {step_profile_id}")
            elif isinstance(step_profile_mode, str) and step_profile_mode:
                lines.append(f"Step profile mode: {step_profile_mode}")
            allow_tool_search = tool_runtime.get("allow_tool_search")
            if isinstance(allow_tool_search, bool):
                lines.append(f"Tool search: {'enabled' if allow_tool_search else 'disabled'}")
            inventory_tool_count = tool_runtime.get("inventory_tool_count")
            visible_tool_count = tool_runtime.get("visible_tool_count")
            hidden_searchable_count = tool_runtime.get("hidden_searchable_count")
            promoted_requested_count = tool_runtime.get("promoted_requested_count")
            promoted_visible_count = tool_runtime.get("promoted_visible_count")
            if isinstance(visible_tool_count, int) and isinstance(inventory_tool_count, int):
                tool_summary = [f"{visible_tool_count} visible", f"{inventory_tool_count} eligible"]
                if isinstance(hidden_searchable_count, int):
                    tool_summary.append(f"{hidden_searchable_count} hidden")
                if isinstance(promoted_requested_count, int) and promoted_requested_count > 0:
                    if (
                        isinstance(promoted_visible_count, int)
                        and promoted_visible_count < promoted_requested_count
                    ):
                        tool_summary.append(
                            f"{promoted_visible_count}/{promoted_requested_count} promoted"
                        )
                    else:
                        tool_summary.append(f"{promoted_requested_count} promoted")
                lines.append(f"Tools: {', '.join(tool_summary)}")

        # Intaris session stats
        intaris_sid = current_session.intaris_session_id or current_session.session_id
        lines.append(f"Intaris session: {intaris_sid}")
        try:
            intaris_session = await self._providers.guardrails.get_session(intaris_sid)
            lines.append(f"Intaris status: {intaris_session.status}")
            if intaris_session.intention:
                lines.append(f"Intention: {intaris_session.intention}")
            stats_parts = [f"{intaris_session.total_calls} total"]
            if intaris_session.approved_count:
                stats_parts.append(f"{intaris_session.approved_count} approved")
            if intaris_session.denied_count:
                stats_parts.append(f"{intaris_session.denied_count} denied")
            if intaris_session.escalated_count:
                stats_parts.append(f"{intaris_session.escalated_count} escalated")
            lines.append(f"Tool calls: {', '.join(stats_parts)}")
        except Exception:
            lines.append("Intaris status: unavailable")
            lines.append("Intaris stats: unavailable")

        if child_sessions:
            lines.append(f"Sub-sessions: {len(child_sessions)}")
            for index, child_session in enumerate(child_sessions, start=1):
                lines.append(
                    f"  [{index}] {child_session.session_id} ({child_session.status}, agent={child_session.agent_id})"
                )
                self._append_session_metadata(lines, child_session, indent="  ")

        if current_session.started_at:
            lines.append(f"Started: {current_session.started_at}")

        return CommandResult(type="system_message", text="\n".join(lines))

    async def _get_context_usage_model_info(self, usage: dict[str, Any]) -> Any | None:
        """Resolve model metadata for cached context usage."""

        if self._providers is None or getattr(self._providers, "llm", None) is None:
            return None
        provider_id = usage.get("provider_id")
        try:
            if provider_id:
                try:
                    return await self._providers.llm.get_model_info(
                        usage["model"], provider_id=provider_id
                    )
                except TypeError:
                    pass
            return await self._providers.llm.get_model_info(usage["model"])
        except Exception:
            return None

    def _append_context_usage_lines(self, lines: list[str], usage: dict[str, Any]) -> None:
        """Append cached context-usage diagnostics to a command response."""

        lines.append(f"Effective context window: {usage['max_context_tokens']:,} tokens")
        max_input_tokens = usage.get("max_input_tokens")
        if isinstance(max_input_tokens, int) and max_input_tokens > 0:
            lines.append(f"Max input tokens: {max_input_tokens:,}")
        lines.append(
            f"Current usage: {usage['prompt_tokens']:,} tokens ({usage['percentage']}% of model window)"
        )

        reserve_output_tokens = usage.get("reserve_output_tokens")
        effective_reserve_output_tokens = usage.get(
            "effective_reserve_output_tokens", reserve_output_tokens
        )
        if isinstance(reserve_output_tokens, int):
            if (
                isinstance(effective_reserve_output_tokens, int)
                and effective_reserve_output_tokens != reserve_output_tokens
            ):
                lines.append(
                    "Requested output tokens: "
                    f"{reserve_output_tokens:,} (controller reserve: "
                    f"{effective_reserve_output_tokens:,} for prompt budgeting)"
                )
            else:
                lines.append(f"Requested output tokens: {reserve_output_tokens:,}")

        effective_prompt_budget = usage.get("effective_prompt_budget")
        if isinstance(effective_prompt_budget, int):
            lines.append(f"Prompt budget: {effective_prompt_budget:,} tokens")

        projection_policy = usage.get("context_projection_policy")
        trigger_tokens = None
        if isinstance(projection_policy, dict):
            trigger_tokens = projection_policy.get("trigger_tokens")
            cross_turn_target = projection_policy.get("cross_turn_target_tokens")
            within_turn_target = projection_policy.get("within_turn_target_tokens")
            if all(
                isinstance(value, int)
                for value in (trigger_tokens, cross_turn_target, within_turn_target)
            ):
                lines.append(
                    f"Context projection: at {trigger_tokens:,} tokens, down to "
                    f"{cross_turn_target:,} at turn start or {within_turn_target:,} within a turn"
                )

        prompt_tokens = usage.get("prompt_tokens")
        if isinstance(prompt_tokens, int):
            status = "healthy"
            if isinstance(effective_prompt_budget, int) and prompt_tokens > effective_prompt_budget:
                status = "prompt budget exceeded"
            elif isinstance(trigger_tokens, int) and prompt_tokens >= trigger_tokens:
                status = "at the projection trigger - the next request projects history or compacts"
            lines.append(f"Context status: {status}")

        self._append_last_llm_usage_lines(lines, usage.get("last_llm_usage"))

    def _append_last_llm_usage_lines(self, lines: list[str], usage: dict[str, Any] | None) -> None:
        """Append provider-reported last-call token usage when available."""

        if not isinstance(usage, dict) or not usage:
            return

        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        total_tokens = usage.get("total_tokens")
        if all(
            isinstance(value, int) for value in (prompt_tokens, completion_tokens, total_tokens)
        ):
            lines.append(
                "Last LLM call tokens: "
                f"{prompt_tokens:,} prompt, {completion_tokens:,} completion, {total_tokens:,} total"
            )

        cache_lines_added = False
        cached_tokens = usage.get("cached_tokens")
        if isinstance(cached_tokens, int):
            lines.append(f"Last LLM call cached tokens: {cached_tokens:,}")
            cache_lines_added = True

        cache_read_tokens = usage.get("cache_read_input_tokens")
        if isinstance(cache_read_tokens, int):
            lines.append(f"Last LLM call cache read tokens: {cache_read_tokens:,}")
            cache_lines_added = True

        cache_write_tokens = usage.get("cache_write_tokens")
        if isinstance(cache_write_tokens, int):
            lines.append(f"Last LLM call cache write tokens: {cache_write_tokens:,}")
            cache_lines_added = True
        cache_creation_tokens = usage.get("cache_creation_input_tokens")
        if not isinstance(cache_write_tokens, int) and isinstance(cache_creation_tokens, int):
            lines.append(f"Last LLM call cache write tokens: {cache_creation_tokens:,}")
            cache_lines_added = True

        if not cache_lines_added:
            lines.append("Last LLM call cache details: not reported by provider")

    def _append_session_metadata(
        self,
        lines: list[str],
        session: SessionModel,
        *,
        indent: str = "",
    ) -> None:
        """Append operator-facing session metadata when it exists."""

        if session.parent_session_id:
            lines.append(f"{indent}Parent session: {session.parent_session_id}")
        if session.previous_session_id:
            lines.append(f"{indent}Previous session: {session.previous_session_id}")
        if session.delegation_mode:
            lines.append(f"{indent}Delegation mode: {session.delegation_mode}")
        if session.delegation_task:
            lines.append(f"{indent}Task summary: {session.delegation_task}")
        if session.result_summary:
            lines.append(f"{indent}Result summary: {session.result_summary}")
        if session.completion_reason:
            lines.append(f"{indent}Completion reason: {session.completion_reason}")

    async def _handle_model(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        arg: str,
        *,
        user_email: str,
        runtime_plan: RuntimeSelectionPlan | None = None,
    ) -> CommandResult:
        """Handle /model [name] — list or switch LLM model."""
        if not arg:
            # List available models
            try:
                if hasattr(self._providers.llm, "list_model_references"):
                    model_refs = await self._providers.llm.list_model_references(
                        acting_user_email=session.user_email or user_email
                    )
                else:
                    model_refs = [
                        {"value": model_id, "model_id": model_id, "provider_id": None}
                        for model_id in await self._providers.llm.list_model_ids()
                    ]
            except Exception:
                model_refs = []

            current, current_provider = await self._current_model_target(
                session, conversation=conversation, agent=agent, user_email=user_email
            )

            if not model_refs:
                return CommandResult(
                    type="system_message",
                    text="No models configured. Add LLM providers in Settings → Providers.",
                )

            lines = ["Available models:"]
            for ref in model_refs:
                model_id = str(ref.get("model_id") or ref.get("value") or "")
                provider_id = ref.get("provider_id")
                value = str(ref.get("value") or model_id)
                marker = " *" if model_id == current and current_provider == provider_id else ""
                default_marker = " [default provider]" if ref.get("is_default_provider") else ""
                lines.append(f"  {value}{marker}{default_marker}")
            current_ref = (
                f"{current_provider}/{current}" if current and current_provider else current
            )
            lines.append(f"\nCurrent: {current_ref or 'system default'}")
            lines.append("Usage: /model <provider_id/model_name>")
            lines.append(
                "Bare /model <model_name> is accepted only when exactly one visible provider "
                "exposes it, or one matching provider is marked default."
            )
            return CommandResult(type="system_message", text="\n".join(lines))

        # Switch model
        if hasattr(self._providers.llm, "resolve_model_reference"):
            try:
                model_id, provider_id = await self._providers.llm.resolve_model_reference(
                    arg,
                    acting_user_email=session.user_email or user_email,
                )
            except ValueError as exc:
                return CommandResult(type="system_message", text=str(exc))
        else:
            try:
                model_ids = await self._providers.llm.list_model_ids()
            except Exception:
                model_ids = []
            if model_ids and arg not in model_ids:
                return CommandResult(
                    type="system_message",
                    text=f"Unknown model: {arg}\nAvailable: {', '.join(model_ids)}",
                )
            model_id = arg
            provider_id = None

        await persist_runtime_selection(
            session_factory=self._session_factory,
            session_cache=self._session_cache,
            conversation=conversation,
            session=session,
            model_override=model_id,
            model_override_provider_id=provider_id,
            runtime_plan=runtime_plan,
        )
        selection = resolve_runtime_selection(agent, session, conversation)
        selected = f"{provider_id}/{model_id}" if provider_id else model_id
        return CommandResult(
            type="system_message",
            text=f"Model switched to: {selected}\nTakes effect on next message.",
            data={"runtime_selection": selection.as_dict()},
        )

    async def _handle_thinking(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        arg: str,
        *,
        user_email: str | None = None,
        runtime_plan: RuntimeSelectionPlan | None = None,
    ) -> CommandResult:
        """Handle /thinking [level] — list or switch reasoning effort."""
        # Determine current model for effort level inference
        selection = resolve_runtime_selection(agent, session, conversation)
        current_model = selection.model
        command = arg.strip().lower()
        if command in {"clear", "reset", "inherit"}:
            await persist_runtime_selection(
                session_factory=self._session_factory,
                session_cache=self._session_cache,
                conversation=conversation,
                session=session,
                reasoning_effort_override=None,
                runtime_plan=runtime_plan,
            )
            selection = resolve_runtime_selection(agent, session, conversation)
            return CommandResult(
                type="system_message",
                text=(
                    "Session thinking override cleared.\n"
                    f"Effective effort: {selection.reasoning_effort or 'inherit routing/provider configuration'} "
                    f"({selection.reasoning_effort_source}).\nTakes effect on next message."
                ),
                data={"runtime_selection": selection.as_dict()},
            )

        # Get supported effort levels
        capability_lookup_succeeded = False
        provider_id = selection.provider_id
        try:
            if not current_model or not provider_id:
                current_model, provider_id = await self._providers.llm.resolve_model_target(
                    explicit_model=current_model,
                    explicit_provider_id=provider_id,
                    acting_user_email=user_email,
                )
            if current_model:
                model_info = await self._providers.llm.get_model_info(
                    current_model,
                    provider_id=provider_id,
                    acting_user_email=user_email,
                )
                available = model_info.reasoning_efforts if model_info.reasoning_efforts else []
                capability_lookup_succeeded = getattr(model_info, "model_id", None) != "unknown"
            else:
                available = []
        except Exception:
            available = []

        current_effort = session.reasoning_effort_override

        if not arg:
            lines = []
            if current_effort:
                lines.append(f"Session thinking override: {current_effort}")
            else:
                lines.append("Session thinking override: Inherit")
            lines.append(
                f"Effective effort: {selection.reasoning_effort or 'inherit routing/provider configuration'} "
                f"({selection.reasoning_effort_source})"
            )
            lines.append(f"Model: {current_model or 'unresolved'}")
            lines.append(f"Provider: {provider_id or 'unresolved'}")
            if available:
                lines.append(f"Available levels: {', '.join(available)}")
            else:
                lines.append(
                    "No thinking effort levels available for current model."
                    if capability_lookup_succeeded
                    else "Thinking capabilities unavailable."
                )
            lines.append(
                "Usage: /thinking <level|default|clear> (reset/inherit = clear; off = none)"
            )
            return CommandResult(type="system_message", text="\n".join(lines))

        normalized_arg = normalize_reasoning_effort("none" if command == "off" else command)
        if normalized_arg is None:
            return CommandResult(
                type="system_message",
                text=(
                    f"Unsupported level: {arg}\nAvailable: {', '.join(available)}"
                    if available
                    else "Unsupported thinking effort."
                ),
            )

        # Provider default is an explicit selection, not inheritance.
        if normalized_arg == "default":
            await persist_runtime_selection(
                session_factory=self._session_factory,
                session_cache=self._session_cache,
                conversation=conversation,
                session=session,
                reasoning_effort_override="default",
                runtime_plan=runtime_plan,
            )
            selection = resolve_runtime_selection(agent, session, conversation)
            return CommandResult(
                type="system_message",
                text="Thinking effort set to provider default; no inherited effort hint.\n"
                "Adaptive Claude models use adaptive thinking without an effort hint.\n"
                "Takes effect on next message.",
                data={"runtime_selection": selection.as_dict()},
            )

        if not capability_lookup_succeeded:
            return CommandResult(
                type="system_message",
                text="Thinking capabilities unavailable. No change was saved. "
                "Use /thinking clear to inherit or retry after metadata is available.",
            )
        if current_model and not available:
            return CommandResult(
                type="system_message",
                text=f"Current model {current_model!r} does not support thinking effort overrides.",
            )

        if available and normalized_arg not in available:
            return CommandResult(
                type="system_message",
                text=f"Unsupported level: {normalized_arg}\nAvailable: {', '.join(available)}",
            )

        await persist_runtime_selection(
            session_factory=self._session_factory,
            session_cache=self._session_cache,
            conversation=conversation,
            session=session,
            reasoning_effort_override=normalized_arg,
            runtime_plan=runtime_plan,
        )
        selection = resolve_runtime_selection(agent, session, conversation)
        return CommandResult(
            type="system_message",
            text=f"Thinking effort set to: {normalized_arg}\nTakes effect on next message.",
            data={"runtime_selection": selection.as_dict()},
        )

    async def _handle_fast(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        arg: str,
        *,
        user_email: str | None,
        runtime_plan: RuntimeSelectionPlan | None = None,
    ) -> CommandResult:
        """Handle /fast [on|off|clear] for the next request's resolved target."""
        session_id = session.session_id
        selection = resolve_runtime_selection(agent, session, conversation)
        current_model = selection.model
        provider_id = selection.provider_id
        normalized = arg.strip().lower()
        if normalized in {"clear", "inherit", "default", "reset"}:
            await persist_runtime_selection(
                session_factory=self._session_factory,
                session_cache=self._session_cache,
                conversation=conversation,
                session=session,
                fast_mode_override=None,
                runtime_plan=runtime_plan,
            )
            selection = resolve_runtime_selection(agent, session, conversation)
            return CommandResult(
                type="system_message",
                text="Fast mode override cleared; inherits agent/profile configuration.\n"
                "Takes effect on next message.",
                data={"runtime_selection": selection.as_dict()},
            )

        supports_fast_mode = False
        capability_known = False
        if self._providers is not None and getattr(self._providers, "llm", None):
            try:
                if not current_model or not provider_id:
                    current_model, provider_id = await self._providers.llm.resolve_model_target(
                        explicit_model=current_model,
                        explicit_provider_id=provider_id,
                        acting_user_email=user_email,
                    )
                model_info = await self._providers.llm.get_model_info(
                    current_model,
                    provider_id=provider_id,
                    acting_user_email=user_email,
                )
                capability_known = getattr(model_info, "model_id", None) != "unknown"
                supports_fast_mode = bool(getattr(model_info, "supports_fast_mode", False))
            except Exception:
                logger.debug(
                    "Failed to resolve fast-mode capability",
                    extra={"extra_data": {"session_id": session_id, "model": current_model}},
                    exc_info=True,
                )

        current = session.fast_mode_override
        if not arg:
            state = "inherit" if current is None else ("on" if current else "off")
            support = (
                "supported; account access and higher pricing can apply"
                if supports_fast_mode
                else "not supported"
                if capability_known
                else "capabilities unavailable"
            )
            effective = (
                "inherit provider configuration"
                if selection.fast_mode is None
                else "on"
                if selection.fast_mode
                else "off"
            )
            return CommandResult(
                type="system_message",
                text=(
                    f"Fast mode: {state} ({support} for {current_model or 'the current model'}).\n"
                    f"Selected request: {effective} ({selection.fast_mode_source}).\n"
                    f"Provider: {provider_id or 'unresolved'}.\n"
                    "This selection does not confirm the speed of a completed request.\n"
                    "Usage: /fast <on|off|clear> (default/reset/inherit = clear)"
                ),
            )

        if normalized not in {"on", "off"}:
            return CommandResult(type="system_message", text="Usage: /fast <on|off|clear>")
        if normalized == "on" and not supports_fast_mode:
            return CommandResult(
                type="system_message",
                text=(
                    f"Current model {current_model!r} does not support fast mode."
                    if capability_known
                    else "Fast-mode capabilities unavailable. No change saved."
                ),
            )
        await persist_runtime_selection(
            session_factory=self._session_factory,
            session_cache=self._session_cache,
            conversation=conversation,
            session=session,
            fast_mode_override=normalized == "on",
            runtime_plan=runtime_plan,
        )
        selection = resolve_runtime_selection(agent, session, conversation)
        return CommandResult(
            type="system_message",
            text=f"Fast mode {'enabled' if normalized == 'on' else 'disabled'}.\nTakes effect on next message.",
            data={"runtime_selection": selection.as_dict()},
        )

    async def _handle_profile(
        self,
        conversation: ConversationModel,
        session: SessionModel,
        agent: AgentDefinition,
        arg: str,
        *,
        runtime_plan: RuntimeSelectionPlan | None = None,
    ) -> CommandResult:
        """Handle /profile [id] — list or switch the current agent runtime profile."""

        current = resolve_conversation_agent_profile(agent, session, conversation)
        if not arg:
            lines = [
                f"Current agent profile: {current.profile_id} ({current.source})",
                "Available profiles:",
            ]
            if agent.agent_profiles:
                for profile_id, profile in sorted(agent.agent_profiles.items()):
                    markers: list[str] = []
                    if profile_id == current.profile_id:
                        markers.append("current")
                    if profile_id == agent.default_agent_profile_id:
                        markers.append("default")
                    if not profile.enabled:
                        markers.append("disabled")
                    suffix = f" [{' / '.join(markers)}]" if markers else ""
                    desc = f" — {profile.description}" if profile.description else ""
                    lines.append(f"  {profile_id}{suffix}{desc}")
            else:
                lines.append("  default [synthetic] — derived from agent LLM configuration")
            lines.append("\nUsage: /profile <profile_id>")
            return CommandResult(type="system_message", text="\n".join(lines))

        try:
            resolved = resolve_agent_profile(agent, arg, source="conversation_command")
        except ValueError as exc:
            return CommandResult(
                type="error", text=str(exc), data={"code": "invalid_agent_profile"}
            )

        from cognis.core.profile_switching import persist_agent_profile_switch

        await persist_agent_profile_switch(
            session_factory=self._session_factory,
            session_cache=self._session_cache,
            conversation=conversation,
            session=session,
            profile_id=resolved.profile_id,
            persist_conversation=True,
            runtime_plan=runtime_plan,
        )
        selection = resolve_runtime_selection(agent, session, conversation)
        return CommandResult(
            type="system_message",
            text=(
                f"Agent profile switched to: {resolved.profile_id}\n"
                "Cleared /model, /thinking, and /fast overrides. Takes effect on next message."
            ),
            data={
                **resolved.audit_metadata(),
                "runtime_selection": selection.as_dict(),
            },
        )

    async def _handle_skill(
        self,
        session: SessionModel,
        agent: AgentDefinition,
        user_email: str,
        arg: str,
    ) -> CommandResult:
        """Handle /skill [name|id] — list or load skills for the current session."""

        if self._session_factory is None:
            return CommandResult(
                type="error",
                text="Skill lookup is unavailable because the database session factory is not configured.",
                data={"code": "skill_unavailable"},
            )

        try:
            from cognis.tools.skills import resolve_skills_for_agent

            async with self._session_factory() as db_session:
                resolved = await resolve_skills_for_agent(
                    db_session,
                    agent,
                    owner_email=user_email,
                )
        except Exception:
            logger.exception(
                "Command /skill failed to resolve skills",
                extra={
                    "extra_data": {"session_id": session.session_id, "agent_id": agent.agent_id}
                },
            )
            return CommandResult(
                type="error",
                text="Could not list available skills for this agent session.",
                data={"code": "skill_resolution_failed"},
            )

        loaded_skill_ids = self._get_loaded_skill_ids(session.session_id)
        activated_skill_ids = self._get_activated_skill_ids(session.session_id)
        if not arg:
            return CommandResult(
                type="system_message",
                text=self._render_skill_list(
                    resolved.skills,
                    loaded_skill_ids=loaded_skill_ids,
                    activated_skill_ids=activated_skill_ids,
                ),
                data={"skill_count": len(resolved.skills)},
            )

        match, candidates = self._resolve_skill_command_match(resolved.skills, arg)
        if match is None:
            if candidates:
                options = "\n".join(
                    f"  {skill.name} ({skill.skill_id})" for skill in candidates[:10]
                )
                return CommandResult(
                    type="error",
                    text=(
                        f"Ambiguous skill: {arg}\n"
                        f"Matching skills:\n{options}\n"
                        "Use /skill <skill_id> to load a specific skill."
                    ),
                    data={
                        "code": "ambiguous_skill",
                        "matches": [
                            {"skill_id": skill.skill_id, "name": skill.name} for skill in candidates
                        ],
                    },
                )
            return CommandResult(
                type="error",
                text=f"Skill not found: {arg}\nUse /skill to list available skills.",
                data={"code": "skill_not_found"},
            )

        return await self._load_skill_for_session(
            session=session,
            agent=agent,
            user_email=user_email,
            skill=match,
        )

    async def _load_skill_for_session(
        self,
        *,
        session: SessionModel,
        agent: AgentDefinition,
        user_email: str,
        skill: Any,
    ) -> CommandResult:
        from cognis.core.skill_assets import PreparedSkillAssets, prepare_loaded_skill_assets
        from cognis.runtime_context import current_runtime_access_context
        from cognis.tools.builtin.skill_management import materialize_loaded_skill_context

        preparation = PreparedSkillAssets()
        if skill.asset_manifest:
            runtime = None
            try:
                if self._skill_runtime_factory is None:
                    raise ValueError("Skill asset preparation runtime is unavailable")
                runtime = await self._skill_runtime_factory(
                    agent.model_copy(deep=True),
                    user_email,
                    conversation_id=session.conversation_id,
                    access_context=current_runtime_access_context.get(),
                )
                preparation = await prepare_loaded_skill_assets(
                    skill_id=skill.skill_id,
                    version_id=skill.version_id,
                    asset_refs=skill.asset_manifest,
                    owner_email=user_email,
                    executor=runtime.executor_connection,
                    artifact_store=self._artifact_store,
                )
            except Exception as exc:
                preparation = PreparedSkillAssets(
                    warning=f"Asset/environment preparation incomplete: {type(exc).__name__}: "
                    f"{exc}. Assets might not be runnable. Correct the executor and reload."
                )
            finally:
                if runtime is not None:
                    await runtime.cleanup()

        tool_payloads = [tool.model_dump(mode="json") for tool in skill.tools]
        _, metadata = materialize_loaded_skill_context(
            skill_id=skill.skill_id,
            name=skill.name,
            description=skill.description,
            instructions=skill.instructions,
            tools=tool_payloads,
            templates=skill.prompt_templates,
            asset_refs=skill.asset_manifest,
            steps=skill.steps,
            tags=skill.tags,
            linked_tool_ids=skill.linked_tool_ids,
            attach_to_all_agents=skill.auto_load,
            version_id=skill.version_id,
            version_number=skill.version_number,
            content_hash=skill.content_hash,
            prepared_assets=preparation.assets
            if not preparation.warning or preparation.assets
            else None,
            python_environment=preparation.python_environment,
            preparation_warning=preparation.warning,
        )
        protected_context = str(metadata.get("protected_context") or "")
        content_hash = (
            skill.content_hash or hashlib.sha256(protected_context.encode("utf-8")).hexdigest()
        )
        declared_tool_ids = [
            item
            for item in metadata.get("discovered_tool_ids", [])
            if isinstance(item, str) and item.strip()
        ]
        loaded_hash = self._get_loaded_skill_context_hash(session.session_id, skill.skill_id)
        already_loaded = loaded_hash == content_hash and not skill.asset_manifest

        if not already_loaded:
            guardrails = getattr(self._providers, "guardrails", None)
            record_events = getattr(guardrails, "record_events", None)
            if not callable(record_events):
                return CommandResult(
                    type="error",
                    text="Skill loading is unavailable because session event storage is not configured.",
                    data={"code": "skill_event_storage_unavailable"},
                )

            event = SessionEvent(
                type="developer_message",
                data={
                    "role": "system",
                    "content": protected_context,
                    "content_type": "text",
                    "source": "loaded_skill",
                    "context_injection": True,
                    "replayable": True,
                    "replay_scope": "same_session",
                    "visibility": "agent_context",
                    "model_role": "system",
                    "trust": "trusted",
                    "kind": "loaded_skill",
                    "append_only_loaded_skill_version": 1,
                    "skill_id": skill.skill_id,
                    "skill_name": skill.name,
                    "version_id": skill.version_id,
                    "version_number": skill.version_number,
                    "content_hash": content_hash,
                    "contract_version": (
                        metadata.get("skill_activation", {}).get("contract_version")
                        if isinstance(metadata.get("skill_activation"), dict)
                        else None
                    ),
                    "activated_tool_ids": declared_tool_ids,
                },
            )
            try:
                append_result = await record_events(
                    session.intaris_session_id or session.session_id,
                    [event],
                    source="cognis_command",
                    idempotency_key=event_idempotency_key(
                        session.intaris_session_id or session.session_id,
                        "slash-skill",
                        skill.skill_id,
                        content_hash,
                        uuid.uuid4().hex if skill.asset_manifest else "",
                    ),
                    retry_missing_session=True,
                    user_email=user_email,
                    agent_id=agent.agent_id,
                    agent_owner_email=agent.owner_email,
                )
                if not append_result.ok:
                    return CommandResult(
                        type="error",
                        text="Skill context could not be persisted. Try again before relying on it.",
                        data={"code": "skill_event_record_failed"},
                    )
                append_recorded_events = getattr(
                    self._session_cache, "append_recorded_events", None
                )
                if callable(append_recorded_events):
                    await append_recorded_events(session, [event], append_result)
            except Exception:
                logger.exception(
                    "Command /skill failed to persist loaded skill context",
                    extra={
                        "extra_data": {
                            "session_id": session.session_id,
                            "agent_id": agent.agent_id,
                            "skill_id": skill.skill_id,
                        }
                    },
                )
                return CommandResult(
                    type="error",
                    text="Skill loading failed while persisting session context.",
                    data={"code": "skill_load_failed"},
                )

        activate_skill_tools = getattr(self._session_cache, "activate_skill_tools", None)
        if activate_skill_tools is not None:
            activate_skill_tools(session.session_id, skill.skill_id, set(declared_tool_ids))

        lines = [f"Loaded skill: {skill.name} ({skill.skill_id})"]
        if preparation.warning:
            lines.append(f"Warning: {preparation.warning}")
        if already_loaded:
            lines.append("Status: already loaded for this session.")
        if declared_tool_ids:
            lines.append(f"Activated tools: {', '.join(sorted(declared_tool_ids))}")
        else:
            lines.append("Activated tools: none declared by this skill.")
        lines.append("Takes effect on the next message.")
        return CommandResult(
            type="system_message",
            text="\n".join(lines),
            data={
                "code": "skill_loaded",
                "skill_id": skill.skill_id,
                "skill_name": skill.name,
                "already_loaded": already_loaded,
                "activated_tool_ids": declared_tool_ids,
                "preparation_warning": preparation.warning,
            },
        )

    def _get_loaded_skill_ids(self, session_id: str) -> set[str]:
        getter = getattr(self._session_cache, "get_loaded_skill_ids", None)
        if getter is None:
            return set()
        return set(getter(session_id))

    def _get_activated_skill_ids(self, session_id: str) -> set[str]:
        getter = getattr(self._session_cache, "get_activated_skill_ids", None)
        if getter is None:
            return set()
        return set(getter(session_id))

    def _get_loaded_skill_context_hash(self, session_id: str, skill_id: str) -> str | None:
        getter = getattr(self._session_cache, "get_loaded_skill_context_hash", None)
        if getter is None:
            return None
        value = getter(session_id, skill_id)
        return value if isinstance(value, str) else None

    @staticmethod
    def _render_skill_list(
        skills: list[Any],
        *,
        loaded_skill_ids: set[str],
        activated_skill_ids: set[str],
    ) -> str:
        if not skills:
            return "No skills are available for this agent session."
        lines = ["Available skills:"]
        for skill in skills:
            markers: list[str] = []
            if skill.attached:
                markers.append("attached")
            if skill.auto_load_instructions or skill.skill_id in loaded_skill_ids:
                markers.append("loaded")
            if skill.skill_id in activated_skill_ids:
                markers.append("activated")
            suffix = f" [{', '.join(markers)}]" if markers else ""
            lines.append(f"  {skill.name} ({skill.skill_id}){suffix}")
            description = (skill.description or skill.instructions or "").replace("\n", " ").strip()
            if description:
                if len(description) > 140:
                    description = description[:137].rstrip() + "..."
                lines.append(f"    {description}")
        lines.append("")
        lines.append("Usage: /skill <skill name or id>")
        return "\n".join(lines)

    @staticmethod
    def _resolve_skill_command_match(skills: list[Any], query: str) -> tuple[Any | None, list[Any]]:
        stripped = query.strip()
        if not stripped:
            return None, []
        exact_id = [skill for skill in skills if skill.skill_id == stripped]
        if len(exact_id) == 1:
            return exact_id[0], []
        if len(exact_id) > 1:
            return None, exact_id
        normalized = _normalize_skill_command_name(stripped)
        exact_name = [
            skill
            for skill in skills
            if skill.name.casefold() == stripped.casefold()
            or _normalize_skill_command_name(skill.name) == normalized
        ]
        if len(exact_name) == 1:
            return exact_name[0], []
        if len(exact_name) > 1:
            return None, exact_name
        return None, []

    async def _handle_lsp(self, *, user_email: str | None = None) -> CommandResult:
        """Handle /lsp — display LSP diagnostics subsystem status."""
        lines: list[str] = []

        executor = self._providers.executor
        statuses = (
            await executor.get_lsp_statuses(owner_email=user_email)
            if hasattr(executor, "get_lsp_statuses")
            else []
        )

        if not statuses:
            lines.append("LSP Diagnostics")
            lines.append("  Status: no executor LSP status available")
            return CommandResult(type="system_message", text="\n".join(lines))

        lines.append("LSP Diagnostics")
        for status in statuses:
            cfg = status.config
            totals = status.totals
            lines.append("")
            lines.append(
                f"{status.executor_id or 'unknown'} ({status.executor_type or 'unknown'}) - {status.state}"
            )
            lines.append(f"  Enabled: {'yes' if status.enabled else 'no'}")
            lines.append(f"  Auto-install: {'yes' if cfg.auto_install else 'no'}")
            lines.append(f"  Timeout: {cfg.diagnostics_timeout_ms}ms")
            lines.append(f"  Max servers: {cfg.max_concurrent_servers}")
            if status.warnings:
                for warning in status.warnings:
                    lines.append(f"  Warning: {warning}")
            if status.state != "ready":
                continue

            active = status.active_servers
            if active:
                lines.append(
                    f"  Active servers ({totals.active_server_count}/{cfg.max_concurrent_servers}):"
                )
                for srv in active:
                    alive_str = "" if srv.alive else " [dead]"
                    lines.append(f"    {srv.server_name}{alive_str}")
                    lines.append(
                        f"      Files: {srv.file_count}, diagnostics: {srv.error_count} errors, {srv.warning_count} warnings"
                    )
                    diag_status = srv.diagnostics
                    if diag_status:
                        pending = int(diag_status.get("pending_uri_count", 0))
                        tracked = int(diag_status.get("tracked_uri_count", 0))
                        sequence = int(diag_status.get("latest_sequence", 0))
                        lines.append(
                            f"      Freshness: {tracked} tracked URI(s), {pending} pending wait(s), latest seq {sequence}"
                        )
                        last_waits = diag_status.get("last_waits")
                        if isinstance(last_waits, list) and last_waits:
                            latest = last_waits[-1]
                            if isinstance(latest, dict):
                                lines.append(
                                    "      Last wait: "
                                    f"{latest.get('status', 'unknown')} in "
                                    f"{latest.get('duration_ms', '?')}ms"
                                )
                    idle = srv.idle_seconds
                    if idle >= 60:
                        lines.append(f"      Idle: {idle // 60}m {idle % 60}s")
                    else:
                        lines.append(f"      Idle: {idle}s")
            else:
                lines.append("  No active servers")

            broken = status.broken_servers
            if broken:
                lines.append(f"  Broken servers ({len(broken)}):")
                for brk in broken:
                    retry = brk.retry_in_seconds
                    retry_str = f"{retry // 60}m {retry % 60}s" if retry >= 60 else f"{retry}s"
                    lines.append(f"    {brk.client_key} (retry in {retry_str})")

            if status.spawning_count > 0:
                lines.append(f"  Spawning: {status.spawning_count} server(s)")

            lines.append(
                f"  Totals: {totals.files_tracked} files tracked, {totals.total_errors} errors, {totals.total_warnings} warnings"
            )

            if status.available_servers:
                lines.append("  Available servers:")
                for srv in status.available_servers:
                    if srv.active:
                        status_str = "active"
                    elif srv.available:
                        status_str = "installed"
                    elif srv.has_auto_install:
                        status_str = "not found (auto-install available)"
                    else:
                        status_str = "not found"
                    lines.append(f"    {srv.server_id} ({srv.extensions}) - {status_str}")

        return CommandResult(
            type="system_message", text="\n".join(line for line in lines if line is not None)
        )

    async def _handle_project(
        self,
        *,
        conversation: ConversationModel,
        user_email: str,
        argument: str,
    ) -> CommandResult:
        """Handle /project [name|id|none] for topic conversations only."""

        refusal = project_assignment_refusal(conversation)
        if refusal is not None:
            return CommandResult(
                type="error",
                text=f"/project is available only in topic chats. {refusal}",
                data={"code": "project_not_assignable"},
            )
        from cognis.store.queries import get_conversation, get_project, list_projects_for_user

        async with self._session_factory() as db:
            row = await get_conversation(db, conversation.conversation_id)
            if row is None:
                return CommandResult(type="error", text="Conversation not found.")
            if not argument:
                current = await get_project(db, row.project_id) if row.project_id else None
                if current is None:
                    text = "This chat is not assigned to a project. Use /project <name> to set one."
                else:
                    text = (
                        f"Project: {current.name} ({current.project_id}). "
                        "Use /project <name> to change or /project none to clear."
                    )
                return CommandResult(
                    type="system_message",
                    text=text,
                    data={"code": "project_status", "project_id": row.project_id},
                )
            target_id: str | None = None
            target_name: str | None = None
            if argument.lower() not in {"none", "clear", "off"}:
                projects = await list_projects_for_user(db, user_email)
                needle = argument.casefold()
                exact = [
                    item
                    for item in projects
                    if item.project_id == argument or item.name.casefold() == needle
                ]
                matches = exact or [item for item in projects if needle in item.name.casefold()]
                if not matches:
                    return CommandResult(
                        type="error",
                        text=f"No active project matches '{argument}'.",
                        data={"code": "project_not_found"},
                    )
                if len(matches) > 1:
                    names = ", ".join(item.name for item in matches[:5])
                    return CommandResult(
                        type="error",
                        text=f"'{argument}' matches several projects: {names}. Be more specific.",
                        data={"code": "project_ambiguous"},
                    )
                target_id = matches[0].project_id
                target_name = matches[0].name
            try:
                await change_conversation_project(
                    db, row, project_id=target_id, user_email=user_email
                )
            except ProjectAssignmentError as exc:
                return CommandResult(type="error", text=str(exc), data={"code": exc.code})
            await db.commit()
        text = (
            f"Project set to {target_name}. Project context applies from the next message."
            if target_id
            else "Project cleared. This chat is no longer part of a project."
        )
        return CommandResult(
            type="system_message",
            text=text,
            data={
                "code": "conversation_project_changed",
                "conversation_id": conversation.conversation_id,
                "project_id": target_id,
            },
        )

    async def _suggest_projects(
        self,
        conversation: ConversationModel,
        user_email: str,
        partial: str,
        *,
        limit: int,
    ) -> list[SlashCommandSuggestion]:
        if project_assignment_refusal(conversation) is not None:
            return []
        from cognis.store.queries import list_projects_for_user

        async with self._session_factory() as db:
            projects = await list_projects_for_user(db, user_email)
        current = getattr(conversation, "project_id", None)
        suggestions = [
            SlashCommandSuggestion(
                kind="parameter",
                command="/project",
                value=project.name,
                label=project.name,
                description=project.description,
                insert_text=f"/project {project.name}",
                badges=["current"] if project.project_id == current else [],
            )
            for project in projects
            if _matches_suggestion(partial, project.name, project.description)
        ][:limit]
        if current and _matches_suggestion(partial, "none"):
            suggestions.append(
                SlashCommandSuggestion(
                    kind="parameter",
                    command="/project",
                    value="none",
                    label="none",
                    description="Remove this chat from its project",
                    insert_text="/project none",
                )
            )
        return suggestions[:limit]

    def _handle_help(self) -> CommandResult:
        """Handle /help — show available slash commands."""
        return CommandResult(type="system_message", text=_HELP_TEXT)

    async def _handle_executor(
        self,
        *,
        conversation: ConversationModel,
        agent: AgentDefinition,
        user_email: str,
        executor_id: str | None,
    ) -> CommandResult:
        """Handle /executor [executor_id] — Stage 36 multi-executor agents.

        With no argument: show the active executor and the agent's full
        assigned pool (primary + additional) in a system message.
        With an argument: switch the conversation's active executor to that
        id, using the same shared backend helper as the ``switch_executor``
        controller tool.
        """

        # Resolve the agent's executor pool.
        pool = await self._resolve_executor_pool_for_command(agent, user_email)
        if pool is None:
            return CommandResult(
                type="error",
                text=(
                    "Could not resolve the agent's executor pool. "
                    "This usually means executor policy is unavailable."
                ),
                data={"code": "pool_unavailable"},
            )

        if executor_id:
            from cognis.core.executor_switching import perform_executor_switch

            # Stage 36: when the conversation is a task-step conversation,
            # propagate the switch to the task-level pin so subsequent
            # steps inherit the new binding.
            task_id_for_switch: str | None = None
            if (
                conversation.context.type == "task"
                and isinstance(conversation.context.ref, str)
                and conversation.context.ref
            ):
                task_id_for_switch = conversation.context.ref

            outcome = await perform_executor_switch(
                conversation_id=conversation.conversation_id,
                pool=pool,
                executor_id=executor_id,
                actor="user",
                session_factory=self._session_factory,
                reason="user requested via /executor",
                task_id=task_id_for_switch,
            )
            data: dict[str, Any] = {
                "code": "executor_switched" if outcome.status == "ok" else "executor_switch_failed",
            }
            if outcome.target is not None:
                data["executor_id"] = outcome.target.executor_id
                data["is_primary"] = outcome.is_primary
            if outcome.status == "error" and outcome.error_reason:
                data["reason"] = outcome.error_reason
            result_type = "system_message" if outcome.status == "ok" else "error"
            return CommandResult(
                type=result_type,
                text=outcome.to_user_message(),
                data=data,
            )

        # No argument: show pool status.
        return self._render_executor_status(conversation, pool)

    async def _resolve_executor_pool_for_command(
        self,
        agent: AgentDefinition,
        user_email: str,
    ) -> Any:
        """Resolve the agent's executor pool for /executor display/switch."""

        from cognis.core.executor_policy import load_executor_policy
        from cognis.core.executor_pool import resolve_executor_pool

        if self._session_factory is None:
            return None
        try:
            policy = await load_executor_policy(self._session_factory)
        except Exception:
            logger.debug("/executor: failed to load executor policy", exc_info=True)
            return None
        try:
            return await resolve_executor_pool(
                session_factory=self._session_factory,
                agent_execution=(agent.execution if isinstance(agent.execution, dict) else {}),
                user_email=user_email,
                executor_owner_email=user_email,
                policy=policy,
            )
        except Exception:
            logger.debug("/executor: failed to resolve executor pool", exc_info=True)
            return None

    def _render_executor_status(
        self,
        conversation: ConversationModel,
        pool: Any,
    ) -> CommandResult:
        """Render a system message describing the active executor and pool."""

        active_id = getattr(conversation, "active_executor_id", None)
        active_target = pool.by_id(active_id) if active_id else None
        all_targets = pool.all

        lines: list[str] = []
        if active_target is not None:
            kind = "primary" if active_target.is_primary else "additional"
            lines.append(
                f"Active executor: {active_target.executor_id} "
                f"({active_target.executor_type}) [{kind}]"
            )
            lines.append(f"  State: {active_target.state.value}")
            if active_target.description:
                lines.append(f"  Description: {active_target.description}")
            tool_count = len(active_target.observed_tool_names or ()) or len(
                active_target.enabled_tools
            )
            lines.append(f"  Tools available: {tool_count}")
        elif active_id:
            lines.append(f"Active executor: {active_id} (not in current assigned pool)")
        else:
            lines.append(
                "Active executor: none (the controller will pick a primary "
                "automatically the first time a tool runs)"
            )

        lines.append("")
        if not all_targets:
            lines.append(
                "Assigned executors: none — configure the agent's "
                "execution.executor_id, execution.executor_selector, or "
                "execution.additional_executors."
            )
            return CommandResult(type="system_message", text="\n".join(lines))

        lines.append("Assigned executors:")
        for target in all_targets:
            kind = "primary" if target.is_primary else "additional"
            marker = " [active]" if target.executor_id == active_id else ""
            line = (
                f"  - {target.executor_id} ({target.executor_type}) "
                f"[{kind}] state={target.state.value}{marker}"
            )
            if target.description:
                line += f" — {target.description}"
            lines.append(line)
        lines.append("")
        lines.append("Usage: /executor <executor_id>  (to switch active executor)")
        return CommandResult(type="system_message", text="\n".join(lines))

    async def _handle_approve_deny(
        self,
        conversation: ConversationModel,
        is_approve: bool,
        note: str | None,
        user_email: str,
        *,
        target_id: str | None = None,
    ) -> CommandResult:
        """Resolve a specific approval, or the only actionable approval."""
        conversation_id = conversation.conversation_id
        esc_decision = "approve" if is_approve else "deny"

        durable_rows = []
        durable = None
        if self._notification_service is not None:
            durable_rows = await self._notification_service.list_actionable_escalations(
                user_email=user_email, conversation_id=conversation_id
            )
            if target_id:
                durable = await self._notification_service.find_escalation(
                    notification_id=target_id,
                    user_email=user_email,
                    conversation_id=conversation_id,
                )
        # Read local state after awaited durable lookups. A mirror and its
        # durable row count once; a local-only registration blocks ambiguity.
        local_rows = (
            self._pause_waiter.list_pending(
                pause_type="escalation", conversation_id=conversation_id
            )
            if self._pause_waiter is not None
            else []
        )
        candidates = {escalation_call_id(row): row for row in local_rows}
        for row in durable_rows:
            candidates[row.notification_id] = PendingPause(
                pause_id=row.notification_id,
                pause_type="escalation",
                session_id=row.session_id,
                conversation_id=row.conversation_id,
                context={"tool_name": row.payload.get("tool_name")},
            )
        if not target_id and len(candidates) == 1:
            target = next(iter(candidates))
            durable = next((row for row in durable_rows if row.notification_id == target), None)
            pending = candidates[target]
        elif target_id and durable is not None:
            pending = PendingPause(
                pause_id=durable.notification_id,
                pause_type="escalation",
                session_id=durable.session_id,
                conversation_id=durable.conversation_id,
                context={"tool_name": durable.payload.get("tool_name")},
            )
        else:
            pending = candidates.get(target_id) if target_id else None
        if not target_id and len(candidates) > 1:
            lines = [
                "Multiple approvals are pending. Specify the approval ID; nothing was resolved."
            ]
            for identifier, candidate in list(candidates.items())[:10]:
                tool = (candidate.context or {}).get("tool_name", "tool call")
                lines.append(
                    f"- {identifier}: {tool} — /approve --id {identifier} "
                    f"or /deny --id {identifier}"
                )
            lines.append(
                "Use /approve --id <approval-id> [note] or /deny --id <approval-id> [note]."
            )
            return CommandResult(
                type="error", text="\n".join(lines), data={"code": "escalation_ambiguous"}
            )
        if pending is None:
            return CommandResult(
                type="system_message",
                text="No matching actionable approval in this conversation."
                if target_id
                else "No pending escalation to resolve.",
            )

        tool_name = (pending.context or {}).get("tool_name", "tool call")

        # Use the unified notification service
        if self._notification_service is not None:
            if durable is None:
                return CommandResult(
                    type="error",
                    text="This approval is expired, unavailable, or not durably registered yet. Nothing was submitted.",
                    data={"code": "escalation_not_actionable"},
                )

            def local_selection_valid() -> bool:
                return target_id is not None or not any(
                    escalation_call_id(row) != pending.pause_id
                    for row in (
                        self._pause_waiter.list_pending(
                            pause_type="escalation", conversation_id=conversation_id
                        )
                        if self._pause_waiter is not None
                        else []
                    )
                )

            resolved = await self._notification_service.resolve_escalation(
                pending.pause_id,
                esc_decision,
                {"note": note or ""},
                user_email=user_email,
                conversation_id=conversation_id,
                require_unique=target_id is None,
                pre_submit_guard=local_selection_valid,
            )
            if not resolved:
                return CommandResult(
                    type="error",
                    text="Could not resolve the pending escalation. It may already be resolved or Intaris rejected the approval update.",
                    data={"code": "escalation_resolve_failed", "call_id": pending.pause_id},
                )
        else:
            # Legacy fallback
            try:
                resolved = await resolve_legacy_approval(
                    self._pause_waiter,
                    pending.pause_id,
                    conversation_id=conversation_id,
                    decision=esc_decision,
                    note=note,
                    submit=self._providers.guardrails.submit_decision,
                    require_unique=target_id is None,
                )
            except Exception:
                return CommandResult(
                    type="error",
                    text="Approval submission failed or is uncertain; nothing was resumed.",
                )
            if not resolved:
                return CommandResult(
                    type="error",
                    text="Approval expired, closed, or is already being resolved; nothing was resumed.",
                )

        verb = "approved" if is_approve else "denied"
        note_suffix = f": {note}" if note else ""
        return CommandResult(
            type="system_message",
            text=f"User {verb} {tool_name} ({pending.pause_id}){note_suffix}",
        )

    async def _handle_gate_resolution(
        self,
        conversation: ConversationModel,
        action: str,
        note: str | None,
        user_email: str,
        *,
        allow_missing: bool = False,
    ) -> CommandResult | None:
        """Resolve a pending workflow gate for the current conversation."""

        pending = await self._find_latest_gate_pause(conversation, user_email)
        if pending is None:
            if allow_missing:
                return None
            return CommandResult(
                type="system_message",
                text="No pending workflow gate to resolve.",
            )

        decision = action
        if action == "retry":
            decision = _find_gate_revise_action(pending) or ""
            if not decision:
                return CommandResult(
                    type="error",
                    text="This paused workflow gate does not offer a retry action.",
                    data={"code": "gate_retry_unavailable", "pause_id": pending.pause_id},
                )
        elif action in {"continue", "cancel"} and not _gate_offers_action(pending, action):
            return CommandResult(
                type="error",
                text=f"This paused workflow gate does not offer a {action} action.",
                data={"code": "gate_action_unavailable", "pause_id": pending.pause_id},
            )

        resolution_data = {"note": note or ""}
        if self._notification_service is not None:
            resolved = await self._notification_service.resolve(
                pending.pause_id,
                decision,
                resolution_data,
                user_email=user_email,
            )
            if not resolved:
                return CommandResult(
                    type="error",
                    text="Could not resolve the pending workflow gate. It may already be resolved.",
                    data={"code": "gate_resolve_failed", "pause_id": pending.pause_id},
                )
        else:
            ok = self._pause_waiter.resolve(
                pending.pause_id,
                PauseResolution(decision=decision, data=resolution_data),
            )
            if not ok:
                return CommandResult(
                    type="error",
                    text="Could not resolve the pending workflow gate. It may already be resolved.",
                    data={"code": "gate_resolve_failed", "pause_id": pending.pause_id},
                )

        note_suffix = f": {note}" if note else ""
        if action == "retry":
            return CommandResult(
                type="system_message",
                text=f"Retrying the paused workflow step{note_suffix}",
            )
        if action == "continue":
            return CommandResult(
                type="system_message",
                text=f"Continuing the paused workflow{note_suffix}",
            )
        return CommandResult(
            type="system_message",
            text=f"Cancelled the paused workflow{note_suffix}",
        )

    async def _find_latest_gate_pause(
        self,
        conversation: ConversationModel,
        user_email: str,
    ) -> Any | None:
        """Return the latest persisted pending gate pause for this conversation."""

        if self._notification_service is not None and hasattr(
            self._notification_service, "list_pending"
        ):
            notifications = await self._notification_service.list_pending(
                user_email,
                conversation_id=conversation.conversation_id,
            )
            for notification in notifications:
                if notification.notification_type != NotificationType.GATE:
                    continue
                pending = self._pause_waiter.get(notification.notification_id)
                if pending is None or pending.resolved:
                    return None
                return pending
            return None

        pending_gates = self._pause_waiter.list_pending(
            pause_type="gate",
            conversation_id=conversation.conversation_id,
        )
        if not pending_gates:
            return None
        return pending_gates[-1]

    async def _cancel_direct_input_pauses(
        self,
        conversation_id: str,
        *,
        user_email: str | None,
        reason: str,
    ) -> int:
        """Cancel direct, non-task input waits for a conversation."""

        cancelled = 0
        for pause in self._pause_waiter.list_pending(conversation_id=conversation_id):
            if pause.task_id is not None or pause.pause_type not in {
                "step_question",
                "auth_challenge",
                "credential_request",
            }:
                continue
            resolution_data = {"reason": reason} if pause.pause_type == "step_question" else {}
            resolved = False
            if self._notification_service is not None:
                resolved = await self._notification_service.resolve(
                    pause.pause_id,
                    "cancel",
                    resolution_data,
                    user_email=user_email,
                )
            if not resolved and self._notification_service is not None:
                with contextlib.suppress(Exception):
                    await self._notification_service.mark_orphaned(
                        pause.pause_id,
                        reason=f"{reason}_recovery",
                    )
            local_resolved = self._pause_waiter.resolve(
                pause.pause_id,
                PauseResolution(decision="cancel", data=resolution_data),
            )
            if resolved or local_resolved:
                cancelled += 1
        return cancelled

    async def stop_conversation(
        self,
        conversation_id: str,
        *,
        user_email: str,
    ) -> bool:
        """Abort active work and live direct pauses for a conversation."""

        stopped_anything = False

        if self._goal_service is not None:
            # Before cancelling: a stop must also hold back the next goal turn
            # when it lands between turns, while the evaluator runs.
            await self._goal_service.pause_for_stop(conversation_id)

        if self._turn_scheduler is not None:
            stopped_anything = await self._turn_scheduler.cancel_turn(conversation_id)

        if await self._cancel_direct_input_pauses(
            conversation_id,
            user_email=user_email,
            reason="user_stop",
        ):
            stopped_anything = True

        pending_pauses = self._pause_waiter.list_pending(conversation_id=conversation_id)
        for pause in pending_pauses:
            if pause.pause_type == "escalation":
                resolved = False
                if self._notification_service is not None:
                    resolved = await self._notification_service.resolve(
                        pause.pause_id,
                        "deny",
                        {"note": "Stopped by user"},
                        user_email=user_email,
                    )
                if not resolved and self._notification_service is not None:
                    with contextlib.suppress(Exception):
                        await self._notification_service.mark_orphaned(
                            pause.pause_id,
                            reason="user_stop_recovery",
                        )
                if resolved or self._pause_waiter.resolve(
                    pause.pause_id,
                    PauseResolution(decision="deny", data={"note": "Stopped by user"}),
                ):
                    stopped_anything = True

        return stopped_anything

    async def _handle_stop(
        self,
        conversation: ConversationModel,
        *,
        user_email: str,
    ) -> CommandResult:
        """Handle /stop or /cancel by aborting active work immediately."""
        stopped_anything = await self.stop_conversation(
            conversation.conversation_id,
            user_email=user_email,
        )

        if not stopped_anything:
            return CommandResult(
                type="system_message",
                text="No active work to stop.",
            )

        return CommandResult(
            type="system_message",
            text="Stopped the current work and cleared any live clarification wait.",
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_HELP_TEXT = """\
Available commands:
  /help              Show this help message
  /lsp               Show LSP diagnostics status
  /executor [id]     Show active executor + assigned pool, or switch active
  /project [name]    Show, set, or clear (none) this topic chat's project
  /model [name]      List available models or switch model
   /thinking [level]  Show or set reasoning effort
    /fast [on|off]     Enable or disable fast model mode
   /yolo [on|off]     DANGEROUS: allow evaluated denials in this conversation
  /profile [id]      List or switch this agent's runtime profile
  /skill [name|id]   List available skills or load one for this session
  /context           Show context window usage
  /info              Show session details and statistics
  /compact           Compact conversation history
  /summarize         Alias for /compact
  /fork [message]    Fork this conversation; optionally start the fork with message
  /goal <condition> [--max N]  Keep working until the condition is met
  /goal [clear|resume]         Show, clear, or resume this chat's goal
  /loop [30m] <text> Repeat a prompt in this chat (self-paced without interval)
  /loop [stop|run] [id|all]  List, stop, or run this chat's loops
  /task <text>       Create a background workflow task
  /research <text>   Create a background research task
  /implement <text>  Create a background implementation task
  /delegate <text>   Create a background workflow task
  /new               Start a new conversation
  /reset             Alias for /new
  /clear             Alias for /new
  /stop              Stop the current work immediately
  /cancel            Alias for /stop
  /approve --id <approval-id> [note]   Approve that action
  /deny --id <approval-id> [note]      Deny that action
  /approve [note] / /deny [note]      Only when one approval is pending
  /retry [note]      Retry paused workflow gate using its revise action
  /continue [note]   Continue paused workflow gate
  /cancel [note]     Cancel paused workflow gate, or stop active work"""


def _infer_reasoning_efforts(model: str) -> list[str]:
    """Best-effort reasoning effort levels for a model."""
    return reasoning_efforts_for_model(model, supports_reasoning=True)


def _normalize_skill_command_name(value: str) -> str:
    return " ".join(value.casefold().split())
