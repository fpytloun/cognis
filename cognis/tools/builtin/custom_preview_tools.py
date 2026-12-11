"""Agent tool that previews one custom block of a Rich deliverable outside the viewer.

The preview is a self-contained HTML document: the same frame runtime
(`window.cognis`) the viewer's sandbox runs, the block's evaluated data and params
as the person sees them, the declared libraries and the block source. A small host
stands in for the viewer: it records what the view asks for (params, action runs,
links) and answers like the viewer would, without running or opening anything.
"""

from __future__ import annotations

import asyncio
import base64
import re
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cognis import json_codec as json
from cognis.core.feedback.primitives import FeedbackError
from cognis.models.tool import NativeToolDefinition as ToolDefinition
from cognis.models.tool import ToolResult, ToolSource
from cognis.rendering.custom_frame import (
    _RUNTIME,
    CUSTOM_FRAME_CHANNEL,
    CUSTOM_FRAME_MAX_HEIGHT,
)
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.tools.builtin.document_action_tools import authorize_document_head, authorized_head

if TYPE_CHECKING:
    from cognis.core.rich_actions import RichActions

DELIVERABLE_CUSTOM_PREVIEW_TOOL = ToolDefinition(
    name="deliverable_custom_preview",
    description=(
        "Render one custom block of a published Rich deliverable (dlv_) as a standalone "
        "HTML artifact for inspection in a browser: the same window.cognis runtime, the "
        "block's data evaluated for you with the given params, its libraries and source. "
        "Params, action runs and links the view requests are recorded in "
        "window.__cognisPreview, never run, and data is not re-evaluated (call again "
        "with other params); input values are not checked. Open "
        "artifact_get_url(mode='view') plus '&raw=1' in the executor browser to screenshot "
        "or click it. Needs write access to the document; the preview is saved in the "
        "document's project."
    ),
    parameters={
        "type": "object",
        "properties": {
            "deliverable_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "dlv_ ID of any revision; the latest revision is previewed.",
            },
            "block": {
                "type": "integer",
                "minimum": 0,
                "maximum": 7,
                "description": "Index of the custom block in document order (default 0).",
            },
            "params": {
                "type": "object",
                "description": "Document params to evaluate with; omitted ones use defaults.",
            },
            "theme": {"type": "string", "enum": ["light", "dark"]},
        },
        "required": ["deliverable_id"],
        "additionalProperties": False,
    },
    source=ToolSource(type="builtin"),
    category="artifact",
    read_only=False,
    mutation_kind="create",
    side_effects=["Creates a private text/html artifact holding the preview."],
    timeout_seconds=90,
    max_result_size=10_000,
)

# Matches CUSTOM_LIBRARIES in ui/src/lib/rich-custom/libraries.ts: the same pinned files,
# read from the standalone build that ships with this controller.
_LIBRARY_SOURCES = {
    "chartjs": "node_modules/chart.js/dist/chart.umd.min.js",
    "d3": "node_modules/d3/dist/d3.min.js",
}

# Approximate viewer tokens (ui/src/lib/components/rich/rich-blocks.css); a reader's
# document accent and palette can differ.
_SERIES = (
    "#38bdf8",
    "#fb7185",
    "#fbbf24",
    "#34d399",
    "#a78bfa",
    "#f97316",
    "#2dd4bf",
    "#f472b6",
    "#a3e635",
    "#60a5fa",
    "#facc15",
    "#c084fc",
)
_THEMES: dict[str, dict[str, str]] = {
    "light": {
        "--cognis-surface": "rgb(246, 248, 251)",
        "--cognis-surface-raised": "rgb(241, 245, 249)",
        "--cognis-text": "rgb(23, 32, 51)",
        "--cognis-text-secondary": "rgb(51, 65, 85)",
        "--cognis-muted": "rgb(100, 116, 139)",
        "--cognis-line": "rgba(51, 65, 85, 0.25)",
        "--cognis-accent": "rgb(3, 105, 161)",
        "--cognis-positive": "rgb(6, 95, 70)",
        "--cognis-warning": "rgb(146, 64, 14)",
        "--cognis-critical": "rgb(153, 27, 27)",
        "--cognis-info": "rgb(7, 89, 133)",
    },
    "dark": {
        "--cognis-surface": "rgb(14, 20, 30)",
        "--cognis-surface-raised": "rgb(27, 37, 52)",
        "--cognis-text": "rgb(248, 250, 252)",
        "--cognis-text-secondary": "rgb(203, 213, 225)",
        "--cognis-muted": "rgb(148, 163, 184)",
        "--cognis-line": "rgba(148, 163, 184, 0.22)",
        "--cognis-accent": "rgb(56, 189, 248)",
        "--cognis-positive": "rgb(187, 247, 208)",
        "--cognis-warning": "rgb(253, 230, 138)",
        "--cognis-critical": "rgb(254, 202, 202)",
        "--cognis-info": "rgb(186, 230, 253)",
    },
}
_SHARED_TOKENS = {
    "--cognis-font-sans": "'Archivo', 'Arial', ui-sans-serif, system-ui, sans-serif",
    "--cognis-font-mono": "'JetBrains Mono', ui-monospace, 'SFMono-Regular', Consolas, monospace",
    "--cognis-radius": "0.5rem",
}

# Stands in for the viewer and the frame shell: it builds the nested srcdoc frame as
# the shell does (custom_frame.py), so the block's `window.parent` is this page, and
# answers the block's requests like the viewer would, without effects.
_HOST = r"""
(() => {
  'use strict';
  const CHANNEL = __CHANNEL__;
  const declared = __DECLARED__;
  const state = __STATE__;
  const frame = __FRAME__;
  const requests = [], errors = [];
  let height = null, runs = 0;
  const copy = value => JSON.parse(JSON.stringify(value));
  const json = value => JSON.stringify(value).replace(/</g, '\\u003c')
    .replace(/\u2028/g, '\\u2028').replace(/\u2029/g, '\\u2029');
  const script = code => '<script>' + code.replace(/<\/script/gi, '<\\/script') + '</scr' + 'ipt>';
  const inner = document.getElementById('view');
  inner.style.colorScheme = frame.theme.mode === 'dark' ? 'dark' : 'light';
  inner.srcdoc = '<!doctype html><html><head><meta charset="utf-8">'
    + '<meta name="viewport" content="width=device-width, initial-scale=1"><style id="cognis-theme"></style>'
    + script('(' + frame.runtime + ')(' + json({ state, theme: frame.theme, actions: frame.actions, assets: frame.assets })
      + ',' + json(CHANNEL) + ',' + frame.maxHeight + ')')
    + frame.libraries.map(script).join('') + '</head><body>' + frame.source;
  const post = message => inner.contentWindow.postMessage(Object.assign({ channel: CHANNEL }, message), '*');
  const reply = (request, ok, value) => post(ok
    ? { type: 'reply', request, ok: true, result: value ?? null }
    : { type: 'reply', request, ok: false, error: value });
  const allowedHost = url => {
    try {
      const parsed = new URL(url);
      if (!['http:', 'https:'].includes(parsed.protocol) || parsed.username || parsed.password) return false;
      return declared.links.some(host => parsed.hostname === host || parsed.hostname.endsWith('.' + host));
    } catch { return false; }
  };
  window.addEventListener('message', event => {
    const m = event.data;
    if (event.source !== inner.contentWindow || !m || typeof m !== 'object' || m.channel !== CHANNEL) return;
    if (m.type === 'resize') { height = m.height; inner.style.height = m.height + 'px'; return; }
    if (m.type === 'error') { errors.push(String(m.message)); return; }
    if (!['set_params', 'run_action', 'open_link'].includes(m.type)) return;
    const activated = navigator.userActivation ? navigator.userActivation.isActive : null;
    const entry = Object.assign({ at: new Date().toISOString(), activated }, copy(m));
    delete entry.channel;
    requests.push(entry);
    if (m.type === 'set_params') {
      const unknown = Object.keys(m.params || {}).find(name => !declared.params.includes(name));
      if (unknown) return reply(m.request, false, 'Parameter ' + unknown + ' is not declared for this view.');
      state.params = Object.assign({}, state.params, m.params);
      reply(m.request, true);
      post({ type: 'state', state: copy(state) });
    } else if (m.type === 'run_action') {
      // Names, permission and gesture only: the viewer also checks input and param values.
      if (!declared.actions.includes(m.name)) return reply(m.request, false, 'Action ' + m.name + ' is not declared for this view.');
      if (!state.can_act) return reply(m.request, false, 'Running actions is not permitted for this view.');
      if (activated === false) return reply(m.request, false, 'Start actions from a click or key press inside the view.');
      const run = { status: 'running', run_id: 'preview-' + (++runs), error: null };
      entry.run_id = run.run_id;
      reply(m.request, true, run);
    } else {
      if (!allowedHost(m.url)) return reply(m.request, false, 'This link is not declared for this view.');
      if (activated === false) return reply(m.request, false, 'Open links from a click or key press inside the view.');
      reply(m.request, true);
    }
  });
  window.__cognisPreview = Object.freeze({
    get requests() { return copy(requests); },
    get errors() { return errors.slice(); },
    get height() { return height; },
    get state() { return copy(state); },
    /** Report a recorded run as finished, as the viewer's `action` event does. */
    finishRun(runId, status = 'completed', error = null) {
      post({ type: 'action', run: { status, run_id: runId, error: status === 'failed' ? error || 'The run did not complete.' : null } });
    },
    /** Replace data, status or error, e.g. to see the loading or failed state. */
    setState(patch) { Object.assign(state, copy(patch)); post({ type: 'state', state: copy(state) }); },
  });
})();
"""


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deliverable_id: str = Field(min_length=1, max_length=64)
    block: int = Field(default=0, ge=0, le=7)
    params: dict[str, Any] = Field(default_factory=dict)
    theme: Literal["light", "dark"] = "light"


def _strings(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _json(value: Any) -> str:
    """JSON safe inside an inline script."""
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _script(code: str) -> str:
    return "<script>" + re.sub(r"</script", r"<\\/script", code, flags=re.IGNORECASE) + "</script>"


def _frame_actions(
    names: list[str], definitions: dict[str, Any], options: dict[str, dict[str, list[Any]]]
) -> dict[str, Any]:
    """Action metadata the frame gets (protocol.ts frameActionMetadata).

    Custom block actions cannot declare file inputs (validated on write).
    """
    result: dict[str, Any] = {}
    for name in names:
        definition = definitions[name]
        inputs: dict[str, Any] = {}
        for key, field in (definition.get("inputs") or {}).items():
            entry = {**field, "label": field.get("label"), "description": field.get("description")}
            if field.get("type") == "enum" and not isinstance(field.get("options"), list):
                entry["options"] = options.get(name, {}).get(key, [])
            default = entry.get("default")
            if isinstance(default, dict) and "bind" in default:
                del entry["default"]
            inputs[key] = entry
        result[name] = {
            "label": definition.get("label"),
            "description": definition.get("description"),
            "confirm": bool(definition.get("confirm")),
            "one_click": definition.get("confirm_in_view") is False,
            "inputs": inputs,
        }
    return result


def _read_libraries(names: list[str]) -> list[str]:
    from cognis.ui_assets import resolve_standalone_asset, resolve_standalone_manifest

    manifest = resolve_standalone_manifest()
    code = []
    for name in names:
        chunk = manifest.chunks.get(_LIBRARY_SOURCES.get(name, "")) if manifest else None
        path = (
            resolve_standalone_asset(chunk["file"], directory=manifest.directory)
            if manifest and isinstance(chunk, dict) and isinstance(chunk.get("file"), str)
            else None
        )
        if path is None:
            raise FeedbackError(
                503, "libraries_unavailable", f"The {name} library is not in this build."
            )
        code.append(path.read_text(encoding="utf-8"))
    return code


def preview_document(
    *,
    title: str,
    source: str,
    libraries: list[str],
    state: dict[str, Any],
    actions: dict[str, Any],
    declared: dict[str, list[str]],
    theme: str,
    assets: dict[str, str] | None = None,
) -> str:
    """Assemble the preview page; the block runs in its nested srcdoc frame."""
    frame = {
        "assets": assets or {},
        "runtime": _RUNTIME,
        "maxHeight": CUSTOM_FRAME_MAX_HEIGHT,
        "libraries": libraries,
        "source": source,
        "theme": {
            "mode": theme,
            "tokens": {
                **_THEMES[theme],
                **_SHARED_TOKENS,
                **{f"--cognis-series-{index}": color for index, color in enumerate(_SERIES, 1)},
            },
            "series": list(_SERIES),
        },
        "actions": actions,
    }
    values = {
        "__CHANNEL__": _json(CUSTOM_FRAME_CHANNEL),
        "__DECLARED__": _json(declared),
        "__STATE__": _json(state),
        "__FRAME__": _json(frame),
    }
    # One pass: an inserted value is never scanned for another placeholder.
    host = re.sub("|".join(values), lambda match: values[match.group(0)], _HOST)
    escaped_title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    surface = _THEMES[theme]["--cognis-surface"]
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        # The nested frame inherits this base URL, not the signed one this page came from.
        '<base href="https://preview.cognis.invalid/">'
        f"<title>Preview: {escaped_title}</title>"
        f"<style>html,body{{margin:0;background:{surface}}}"
        "iframe{display:block;width:100%;height:150px;border:0}</style>"
        '</head><body><iframe id="view" sandbox="allow-scripts" title="Custom view"></iframe>'
        + _script(host)
        + "</body></html>"
    )


def _error(code: str, message: str) -> ToolResult:
    payload = {"error": code, "message": message}
    return ToolResult(output=json.dumps(payload), is_error=True, metadata=payload)


async def handle_custom_preview_tool(
    arguments: dict[str, Any],
    *,
    actions: RichActions | None,
    session_factory: Any | None,
    user_email: str | None,
    runtime_metadata: dict[str, Any],
    source_tool_call_id: str | None,
) -> ToolResult:
    """Authorize like the document action tools, evaluate as the person, write the preview."""
    from sqlalchemy import select

    from cognis.core.artifact_revisions import ContentActor, write_artifact_document
    from cognis.core.content_access import note_content_access
    from cognis.core.content_projects import ContentProjectError, resolve_new_content_project_id
    from cognis.core.evaluation_runtime import EvaluationError
    from cognis.core.rich_custom import (
        CustomSourceUnavailable,
        custom_blocks,
        document_custom_asset,
        document_custom_source,
    )
    from cognis.core.rich_data import for_viewer
    from cognis.models.deliverable import ArtifactRevisionError
    from cognis.store.models import ArtifactRecordRow, DeliverableRow

    project_mismatch = _error(
        "project_mismatch",
        "A preview would be saved outside the document's project. Preview it from work in "
        "the same project, or from work outside any project for a private document.",
    )

    agent_id = runtime_metadata.get("agent_id")
    if actions is None or session_factory is None or not user_email or not agent_id:
        return _error("unavailable", "Custom block previews are not available here.")
    try:
        parsed = _Arguments.model_validate(arguments)
    except ValidationError as exc:
        return _error("invalid_arguments", str(exc.errors(include_url=False)[0]["msg"]))
    actor = ContentActor(
        user_email,
        agent_id,
        runtime_metadata.get("conversation_id"),
        runtime_metadata.get("session_id"),
    )
    try:
        async with session_factory() as db:
            head = await authorized_head(
                db, parsed.deliverable_id, user_email=user_email, runtime_metadata=runtime_metadata
            )
            # The preview holds the document's data, so it must land in the document's
            # project (or none), never in another project this work is shared with.
            project_id = await resolve_new_content_project_id(
                db,
                user_email=user_email,
                agent_id=agent_id,
                conversation_id=actor.conversation_id,
                session_id=actor.session_id,
                requested_project_id=head.project_id,
            )
    except FeedbackError as exc:
        return _error(exc.code, str(exc))
    except ContentProjectError:
        return project_mismatch
    if project_id != head.project_id:
        return project_mismatch
    await hydrate_deliverable_payload(head, actions.store)
    payload = head.rich_payload or {}
    found = list(custom_blocks(payload))
    if parsed.block >= len(found):
        return _error(
            "not_found",
            f"The document has {len(found)} custom block(s); block {parsed.block} does not exist.",
        )
    block, path = found[parsed.block]
    declared = {
        "params": _strings(block.get("params")),
        "actions": _strings(block.get("actions")),
        "links": _strings(block.get("links")),
    }
    try:
        if isinstance(block.get("source"), str):
            source = block["source"]
        else:
            source = await document_custom_source(
                session_factory, actions.store, head, str(block.get("source_artifact"))
            )
        libraries = await asyncio.to_thread(_read_libraries, _strings(block.get("libraries")))
        # Inlined as data: URLs, as the viewer delivers them.
        assets: dict[str, str] = {}
        declared_assets: dict[str, str] = block.get("assets") or {}
        for name, artifact_id in declared_assets.items():
            kind, content = await document_custom_asset(
                session_factory, actions.store, head, artifact_id
            )
            assets[name] = f"data:{kind};base64,{base64.b64encode(content).decode('ascii')}"
    except CustomSourceUnavailable as exc:
        return _error("source_unavailable", str(exc))
    except FeedbackError as exc:
        return _error(exc.code, str(exc))

    state: dict[str, Any] = {
        "data": {},
        "params": {},
        "status": "fresh",
        "error": None,
        "can_act": bool(declared["actions"]),
    }
    options: dict[str, dict[str, list[Any]]] = {}
    if payload.get("data_sources"):
        try:
            evaluated = await actions.data.evaluate(head, parsed.params, viewer_email=user_email)
        except EvaluationError as exc:
            state.update(status="failed", error=f"Evaluation failed: {exc}")
        else:
            # Dynamic enum choices as one list per input, as the frame receives them.
            options = for_viewer(evaluated, shared_choices=False).action_options
            state["params"] = {name: evaluated.params.get(name) for name in declared["params"]}
            result = evaluated.blocks.get(path)
            if result is not None:
                state.update(status=result.status, error=result.error)
                data = result.fields.get("data")
                if isinstance(data, dict):
                    state["data"] = data
    document = preview_document(
        title=str(block.get("title") or "Custom view"),
        source=source,
        libraries=libraries,
        state=state,
        actions=_frame_actions(declared["actions"], payload.get("actions") or {}, options),
        declared=declared,
        theme=parsed.theme,
        assets=assets,
    )

    async def same_project(db: Any, artifact_id: str, _created: bool) -> None:
        # Checked again inside the write: neither a chat shared meanwhile nor a document
        # moved or made private meanwhile may leave its data in another project. The
        # source row lock serializes this with a scope change of the document; one that
        # commits after this write leaves the preview as a snapshot (documented).
        source_row = await db.scalar(
            select(DeliverableRow)
            .where(DeliverableRow.deliverable_id == head.deliverable_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        try:
            await authorize_document_head(
                db, head.deliverable_id, user_email=user_email, runtime_metadata=runtime_metadata
            )
        except FeedbackError as exc:
            raise ArtifactRevisionError(exc.code, str(exc)) from exc
        saved = await db.get(ArtifactRecordRow, artifact_id)
        if source_row is None or saved is None or saved.project_id != source_row.project_id:
            raise ArtifactRevisionError(
                "project_mismatch", "A preview would be saved outside the document's project."
            )

    try:
        row, view = await write_artifact_document(
            session_factory=session_factory,
            artifact_store=actions.store,
            actor=actor,
            content=document.encode("utf-8"),
            filename=f"custom-preview-{parsed.block}.html",
            mime_type="text/html",
            kind=None,
            purpose="custom_preview",
            project_id=head.project_id,
            source_tool_call_id=source_tool_call_id,
            transaction_participant=same_project,
        )
    except ArtifactRevisionError as exc:
        return _error(exc.code, str(exc))
    # The preview hands the document's source and evaluated data to the agent.
    note_content_access("deliverable", head.deliverable_id, "agent")
    result_payload = {
        "status": "saved",
        **view.as_dict(),
        "filename": row.filename,
        "size_bytes": int(row.size_bytes or 0),
        "deliverable_id": head.deliverable_id,
        "block_path": path,
        "block_title": block.get("title"),
        "data_status": state["status"],
        "data_error": state["error"],
        "params": state["params"],
        "next": "artifact_get_url(artifact_id, mode='view'), add &raw=1 to the URL so the "
        "preview is the top page, open it in the executor browser; read "
        "window.__cognisPreview.requests and .errors after interacting.",
    }
    return ToolResult(
        output=json.dumps(result_payload, ensure_ascii=False), metadata=result_payload
    )
