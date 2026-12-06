"""artifact_lifecycle_rule: an agent manages lifecycle rules for its person.

The tool adapts :class:`ContentLifecycleRuleService` for an agent viewer: the
person's own rules, and the instance rules when the person is an instance admin.
The admin role is read from the person's account on every call, never from the
arguments, and the service enforces it. Every rule an agent creates starts in
monitor; it activates one only after a sweep monitored it (plus 7 days for an
instance rule that trashes documents). Instance rules change only when Intaris
decided the call, which the tool router records. The rule draft schema is derived from
:class:`LifecycleRuleInput`, the model the service validates, so the model-facing
schema and validation cannot diverge.

Creating a rule and activating one need a preview of the same draft in the same
turn: ``preview`` records the draft's digest for the turn and ``create`` or an
``update`` to ``active`` refuses a draft that was not previewed. The ledger is
in memory; a turn runs on one replica, and losing it only asks for a new preview.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from cognis.core.content_lifecycle_rule_service import (
    ContentLifecycleRuleService,
    LifecyclePreviewRequest,
    LifecycleRuleError,
    RuleViewer,
)
from cognis.core.content_lifecycle_rules import LifecycleRuleInput, RuleLevel, condition_json
from cognis.models.tool import NativeToolDefinition as ToolDefinition
from cognis.models.tool import (
    NativeToolOperation,
    ToolMutationKind,
    ToolResult,
    ToolSource,
    ToolValueSemantics,
)
from cognis.store.queries import get_active_user

_SOURCE = ToolSource(type="builtin")
TOOL_NAME = "artifact_lifecycle_rule"
WRITE_ACTIONS = frozenset({"create", "update", "delete", "reorder"})
PREVIEW_TTL_SECONDS = 2 * 60 * 60
PREVIEW_LEDGER_SIZE = 1024
_SAMPLES = 20


def _strip(value: Any) -> Any:
    if isinstance(value, list):
        return [_strip(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: _strip(item)
        for key, item in value.items()
        if key not in {"title", "description", "discriminator"}
    }


def _rule_schema() -> tuple[dict[str, Any], dict[str, Any]]:
    """The draft schema of a rule and its definitions."""
    schema = _strip(LifecycleRuleInput.model_json_schema(ref_template="#/definitions/{model}"))
    definitions = schema.pop("$defs")
    return schema, definitions


RULE_SCHEMA, RULE_DEFINITIONS = _rule_schema()
# Which rules list and reorder work on, with the model's own values and default.
_LEVEL = RULE_SCHEMA["properties"]["level"]
_RULE_ID = {"type": "string", "minLength": 1, "maxLength": 64}
_PAGE = {
    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
    "cursor": {
        "type": "string",
        "maxLength": 200,
        "description": "next_cursor of the previous page.",
    },
}


def _operation(
    action: str,
    summary: str,
    mutation: ToolMutationKind,
    properties: dict[str, Any],
    required: tuple[str, ...] = (),
    *,
    example: dict[str, Any],
    side_effects: tuple[str, ...] = (),
) -> NativeToolOperation:
    uses_rule = "rule" in properties
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"action": {"type": "string", "const": action}, **properties},
        "required": ["action", *required],
        "additionalProperties": False,
    }
    if uses_rule:
        schema["definitions"] = RULE_DEFINITIONS
    return NativeToolOperation(
        operation=action,
        summary=summary,
        mutation_kind=mutation,
        input_schema=schema,
        semantics=ToolValueSemantics(
            omitted="optional fields take their defaults",
            null="only rule.mode, which is null for a person's rule",
            arrays="rule_ids names every rule of the level once, in the new order",
            concurrency=(
                "may run concurrently with other reads"
                if mutation is ToolMutationKind.READ
                else "compare-and-set on expected_revision; a changed rule is refused"
            ),
        ),
        examples=[{"action": action, **example}],
        side_effects=list(side_effects),
    )


_DRAFT_EXAMPLE = {
    "name": "Old chat images",
    "state": "monitor",
    "conditions": {
        "all": [
            {"field": "kind", "op": "eq", "value": "image"},
            {"field": "access_age", "op": "older_than", "value": "180d"},
            {"not": {"field": "label.keep", "op": "exists"}},
        ]
    },
    "action": {"type": "trash_documents"},
}

ARTIFACT_LIFECYCLE_RULE_TOOL = ToolDefinition(
    name=TOOL_NAME,
    description=(
        "Manage lifecycle rules, which move matching documents and files to Trash on a "
        "schedule or keep them. level=user (default): the user's own rules, matching only "
        "their content. level=instance: rules over everyone's content, only when the user "
        "is an instance admin (otherwise refused); each is mode=enforced (applies whatever "
        "a person's rules say) or mode=default (applies where no rule of the person "
        "matches). list: rules of a level in evaluation order (the first matching rule "
        "decides; instance: enforced first, then default). preview: what a draft or saved "
        "rule would do now, with examples and what stays because it is in use; for an "
        "instance rule, totals across everyone's content per owner. create and an update "
        "to state=active need a preview of the same level, mode, conditions and action in "
        "this turn. Every new rule starts in monitor (records what it would do, changes "
        "nothing); activate it only after a run has monitored it, and an instance rule "
        "with trash_documents only after 7 days in monitor. Changes to instance rules need "
        "an Intaris decision and are refused while guardrails are off for the agent. "
        "runs/run_items: run history. Conditions are "
        "all/any/not groups (at most 4 deep, 32 conditions) of {field, op, value}: kind, "
        "purpose, format, presentation, status, content_kind (eq, ne, in, not_in); "
        "mime_type (eq, in, glob); filename, title (eq, in, glob, regex, "
        "case_insensitive); project_id, conversation_id, owner_agent_id, author_agent_id, "
        "author_email, origin (eq, in, not_in, exists); label.<key> (exists, missing, eq, "
        "in, glob, regex); size_bytes, total_bytes, stored_bytes, revision_count, "
        "revision_number (lt, le, gt, ge, between [low, high]); created_age, modified_age, "
        "access_age (older_than, newer_than with durations like 90d, 6h, 2w); is_shared, "
        "has_public_link, is_favorite, in_project, chat_attachment (eq true/false). "
        "Actions: trash_revisions (keep_last, keep_all_younger_than, daily_for, weekly_for, "
        "monthly_for, timezone required with periods), trash_documents, expire_temporary "
        "(older_than, at least 1h), keep. Instance rules may also test owner_email (eq, in, "
        "glob, regex) and count periods in UTC. Chat attachments are touched only by a rule "
        "whose top level requires chat_attachment eq true and access_age older_than. Rules "
        "never remove anything in use."
    ),
    parameters={},
    native_operations=[
        _operation(
            "list",
            "List the user's lifecycle rules, or the instance rules, in evaluation order.",
            ToolMutationKind.READ,
            {"level": _LEVEL},
            example={},
        ),
        _operation(
            "preview",
            "Show what a draft or saved rule would do now (an instance rule across "
            "everyone's content); changes nothing.",
            ToolMutationKind.READ,
            {"rule": RULE_SCHEMA, "rule_id": _RULE_ID},
            example={"rule": _DRAFT_EXAMPLE},
        ),
        _operation(
            "create",
            "Add a rule in monitor after previewing it in this turn.",
            ToolMutationKind.CREATE,
            {"rule": RULE_SCHEMA},
            ("rule",),
            example={"rule": _DRAFT_EXAMPLE},
            side_effects=("Adds a lifecycle rule; in monitor it only records what it would do.",),
        ),
        _operation(
            "update",
            "Replace a rule; activating it needs a preview of the same draft in this turn.",
            ToolMutationKind.UPDATE,
            {
                "rule_id": _RULE_ID,
                "rule": RULE_SCHEMA,
                "expected_revision": {"type": "integer", "minimum": 1},
            },
            ("rule_id", "rule", "expected_revision"),
            example={
                "rule_id": "lcr_0123456789abcdef0123456789abcdef",
                "rule": {**_DRAFT_EXAMPLE, "state": "active"},
                "expected_revision": 2,
            },
            side_effects=(
                "An active rule acts on its next run on matching content that nothing uses: "
                "trash_documents and trash_revisions move it to Trash, where the owner can "
                "restore it during the Trash period; expire_temporary removes unsent uploads "
                "for good, without Trash.",
            ),
        ),
        _operation(
            "delete",
            "Delete a rule and its run history.",
            ToolMutationKind.DELETE,
            {"rule_id": _RULE_ID, "expected_revision": {"type": "integer", "minimum": 1}},
            ("rule_id", "expected_revision"),
            example={"rule_id": "lcr_0123456789abcdef0123456789abcdef", "expected_revision": 3},
            side_effects=("Removes the rule; content it moved to Trash stays there.",),
        ),
        _operation(
            "reorder",
            "Set the evaluation order of the user's rules or of the instance rules.",
            ToolMutationKind.UPDATE,
            {
                "level": _LEVEL,
                "rule_ids": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 64},
                    "maxItems": 100,
                },
            },
            ("rule_ids",),
            example={"rule_ids": ["lcr_0123456789abcdef0123456789abcdef"]},
            side_effects=("Changes which rule of the level decides first.",),
        ),
        _operation(
            "runs",
            "Run history of a rule, newest first.",
            ToolMutationKind.READ,
            {"rule_id": _RULE_ID, **_PAGE},
            ("rule_id",),
            example={"rule_id": "lcr_0123456789abcdef0123456789abcdef"},
        ),
        _operation(
            "run_items",
            "What one run did with each item it planned, and why kept items stayed.",
            ToolMutationKind.READ,
            {"run_id": {"type": "string", "minLength": 1, "maxLength": 64}, **_PAGE},
            ("run_id",),
            example={"run_id": "lcrun_0123456789abcdef0123456789abcdef"},
        ),
    ],
    source=_SOURCE,
    category="artifact",
    read_only=False,
    non_bypassable=True,
    timeout_seconds=60,
    max_result_size=40_000,
)


def draft_digest(rule_id: str | None, rule: LifecycleRuleInput) -> str:
    """What a preview stands for: the rule and its behaviour, not its name or state.

    Level and mode count: an enforced instance rule overrides a person's keep rules
    that a default one yields to, so its preview shows different content.
    """
    canonical = {
        "rule_id": rule_id,
        "level": rule.level,
        "mode": rule.mode,
        "conditions": condition_json(rule.conditions),
        "action": rule.action.model_dump(mode="json"),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


@dataclass(slots=True)
class PreviewLedger:
    """Drafts previewed per (session, turn), bounded and expiring."""

    _entries: OrderedDict[tuple[str, str], tuple[float, set[str]]] = field(
        default_factory=OrderedDict
    )

    def record(self, key: tuple[str, str], digest: str) -> None:
        """Remember that ``digest`` was previewed in this turn."""
        now = time.monotonic()
        _stamp, digests = self._entries.pop(key, (now, set()))
        digests.add(digest)
        self._entries[key] = (now, digests)
        while len(self._entries) > PREVIEW_LEDGER_SIZE:
            self._entries.popitem(last=False)

    def seen(self, key: tuple[str, str], digest: str) -> bool:
        """Whether ``digest`` was previewed in this turn and has not expired."""
        entry = self._entries.get(key)
        if entry is None:
            return False
        stamp, digests = entry
        if time.monotonic() - stamp > PREVIEW_TTL_SECONDS:
            self._entries.pop(key, None)
            return False
        return digest in digests


def _result(payload: Any) -> ToolResult:
    return ToolResult(output=json.dumps(payload), metadata={"result": payload})


def _refusal(code: str, message: str, **details: Any) -> ToolResult:
    payload = {"error": code, "message": message, **details}
    return ToolResult(output=json.dumps(payload), is_error=True, metadata=payload)


def _turn_key(runtime_metadata: dict[str, Any] | None) -> tuple[str, str] | None:
    metadata = runtime_metadata or {}
    session_id, turn_id = metadata.get("session_id"), metadata.get("turn_id")
    if isinstance(session_id, str) and session_id and isinstance(turn_id, str) and turn_id:
        return session_id, turn_id
    return None


async def acting_viewer(session_factory: Any, email: str) -> RuleViewer:
    """The agent's viewer with its person's instance role as stored now.

    Read on every call, so granting or revoking the admin role applies to the next
    call; a disabled or unknown account is never an admin.
    """
    async with session_factory() as session:
        person = await get_active_user(session, email)
    admin = person is not None and person.role == "admin"
    return RuleViewer(email=email, is_admin=admin, kind="agent")


async def handle_lifecycle_rule_tool(
    arguments: dict[str, Any],
    *,
    rules: ContentLifecycleRuleService,
    previews: PreviewLedger,
    session_factory: Any,
    user_email: str,
    runtime_metadata: dict[str, Any] | None,
) -> ToolResult:
    """Run one validated operation for the agent's person."""
    action = arguments["action"]
    turn = _turn_key(runtime_metadata)
    try:
        draft = (
            LifecycleRuleInput.model_validate(arguments["rule"]) if "rule" in arguments else None
        )
    except ValidationError as exc:
        errors = exc.errors()
        # The rule's own checks (pattern, depth, fields) say what is wrong; the union's
        # other branches only add "Field required" noise before them.
        checks = [error["msg"] for error in errors if error["type"] == "value_error"]
        return _refusal(
            "invalid_rule",
            "The rule is not valid; correct it and try again.",
            errors=(checks or [error["msg"] for error in errors])[:5],
        )
    viewer = await acting_viewer(session_factory, user_email)
    try:
        if action in WRITE_ACTIONS:
            refused = await _write_refusal(rules, viewer, arguments, draft, runtime_metadata)
            if refused is not None:
                return refused
        if action == "list":
            views = await rules.list_rules(viewer, arguments.get("level", "user"))
            return _result({"rules": [view.model_dump(mode="json") for view in views]})
        if action == "preview":
            rule_id = arguments.get("rule_id")
            if draft is None and rule_id is None:
                return _refusal(
                    "invalid_rule", "Preview a rule draft (rule), a saved rule (rule_id), or both."
                )
            if draft is None:
                # Preview the very snapshot the digest names, so an edit saved while the
                # preview runs is not vouched for.
                draft = await _saved_draft(rules, viewer, str(rule_id))
            # An instance rule is previewed across everyone's content, as the sweep runs it.
            scope = "instance" if draft.level == "instance" else "mine"
            preview = await rules.preview(
                viewer, LifecyclePreviewRequest(rule=draft, rule_id=rule_id, scope=scope)
            )
            if turn is not None:
                previews.record(turn, draft_digest(rule_id, draft))
            payload = preview.model_dump(mode="json")
            payload["samples"] = payload["samples"][:_SAMPLES]
            payload["groups"] = payload["groups"][:_SAMPLES]
            return _result(payload)
        if action == "create":
            assert draft is not None
            if not _previewed(previews, turn, None, draft):
                return _not_previewed()
            view = await rules.create_rule(viewer, draft)
            return _result({"status": "created", "rule": view.model_dump(mode="json")})
        if action == "update":
            assert draft is not None
            rule_id = str(arguments["rule_id"])
            if draft.state == "active" and not _previewed(previews, turn, rule_id, draft):
                return _not_previewed()
            view = await rules.update_rule(
                viewer, rule_id, draft, expected_revision=int(arguments["expected_revision"])
            )
            return _result({"status": "updated", "rule": view.model_dump(mode="json")})
        if action == "delete":
            await rules.delete_rule(
                viewer,
                str(arguments["rule_id"]),
                expected_revision=int(arguments["expected_revision"]),
            )
            return _result({"status": "deleted", "rule_id": arguments["rule_id"]})
        if action == "reorder":
            views = await rules.reorder(
                viewer, arguments.get("level", "user"), list(arguments["rule_ids"])
            )
            return _result({"rules": [view.model_dump(mode="json") for view in views]})
        if action == "runs":
            page = await rules.list_runs(
                viewer,
                str(arguments["rule_id"]),
                limit=int(arguments.get("limit", 20)),
                cursor=arguments.get("cursor"),
            )
            return _result(page.model_dump(mode="json"))
        page_items = await rules.run_items(
            viewer,
            str(arguments["run_id"]),
            limit=int(arguments.get("limit", 20)),
            cursor=arguments.get("cursor"),
        )
        return _result(page_items.model_dump(mode="json"))
    except LifecycleRuleError as exc:
        return _refusal(exc.code, exc.message, **exc.details)
    except ValueError:
        return _refusal("invalid_cursor", "Invalid cursor; start without one.")


async def _write_refusal(
    rules: ContentLifecycleRuleService,
    viewer: RuleViewer,
    arguments: dict[str, Any],
    draft: LifecycleRuleInput | None,
    runtime_metadata: dict[str, Any] | None,
) -> ToolResult | None:
    """Refuse a write the person may not make, before any preview is asked for.

    The levels a write touches are the stored rule's (update, delete; looking it up
    also gives a non-admin the real refusal), the draft's and the order's. Instance
    rules change only after Intaris decided the call: an agent with guardrails off is
    approved without it (``intaris_decided`` is set by the tool router, never by the
    call), and that must not reach rules over everyone's content.
    """
    levels: set[RuleLevel] = set()
    if arguments["action"] in {"update", "delete"}:
        levels.add((await rules.get_rule(viewer, str(arguments["rule_id"]))).level)
    if arguments["action"] == "reorder":
        levels.add(arguments.get("level", "user"))
    if draft is not None:
        levels.add(draft.level)
    for level in sorted(levels):
        rules.require_level(viewer, level)
    if "instance" in levels and (runtime_metadata or {}).get("intaris_decided") is not True:
        return _refusal(
            "evaluation_required",
            "Instance lifecycle rules change only after Intaris approves the change, and "
            "guardrails are off for this agent. Make the change in Library → Lifecycle "
            "rules, or turn guardrails on for the agent.",
        )
    return None


async def _saved_draft(
    rules: ContentLifecycleRuleService, viewer: RuleViewer, rule_id: str
) -> LifecycleRuleInput:
    view = await rules.get_rule(viewer, rule_id)
    assert view.conditions is not None
    return LifecycleRuleInput(
        level=view.level,
        mode=view.mode,
        name=view.name,
        state=view.state,
        conditions=view.conditions,
        action=view.action,
    )


def _previewed(
    previews: PreviewLedger,
    turn: tuple[str, str] | None,
    rule_id: str | None,
    draft: LifecycleRuleInput,
) -> bool:
    return turn is not None and previews.seen(turn, draft_digest(rule_id, draft))


def _not_previewed() -> ToolResult:
    return _refusal(
        "preview_required",
        "Preview this rule first with action=preview and the same conditions and action "
        "(and rule_id for a saved rule) in this turn, check what it would move to Trash, "
        "then repeat this call.",
    )
