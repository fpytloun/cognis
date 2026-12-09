"""Single-file publications using the canonical browser content renderer."""

from __future__ import annotations

import base64
import gzip
import html
import re
from typing import Any

from cognis import json_codec as json
from cognis.rendering.deliverables import DeliverableRenderError
from cognis.rendering.rich_visuals import MediaReference
from cognis.ui_assets import StandaloneAssetManifest, resolve_standalone_manifest

_OFFLINE_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; font-src data:; media-src data:;"
)
# A live app compiles the embedded DuckDB engine and runs it in a worker made from a blob.
# Its queries never reach the network: the engine's external access is off as well.
_LIVE_CSP = (
    "default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval' blob:; "
    "worker-src blob:; connect-src blob:; style-src 'unsafe-inline'; "
    "img-src data: blob:{tiles}; font-src data:; media-src data:;"
)
# The engine files `ui/scripts/build-live-engine.mjs` writes, by embedding element ID
# (`LIVE_ASSETS` in ui/src/lib/components/rich/live-export/engine.ts).
_LIVE_ENGINE_FILES = {
    "cognis-live-engine": "engine.wasm.gz",
    "cognis-live-worker": "worker.js.gz",
    "cognis-live-icu": "icu.wasm.gz",
    "cognis-live-json": "json.wasm.gz",
}


def render_offline_html(
    row: Any, *, payload: dict[str, Any], media_resolver: Any, theme_family: str | None = None
) -> str:
    """Embed the offline browser bundle and authorized media without network URLs."""

    manifest = resolve_standalone_manifest(offline=True)
    if manifest is None:
        raise DeliverableRenderError("offline_assets_unavailable")
    media: dict[str, str] = {}
    for key, item in (payload.get("media_manifest") or {}).items():
        reference = MediaReference(
            ref_id=key, artifact_id=None, alt="", credit=None, mime_type=item.get("mime_type")
        )
        resolved = media_resolver(reference, "html")
        if resolved is not None:
            media[key] = resolved.src
    return _document(
        row,
        manifest,
        csp=_OFFLINE_CSP,
        template_data={"payload": payload, "media": media, "themeFamily": theme_family},
        attributes='data-offline="true"',
    )


def render_live_html(
    row: Any,
    *,
    payload: dict[str, Any],
    live: dict[str, Any],
    media: dict[str, str],
    catalog: bytes,
    theme_family: str | None = None,
    tile_origin: str | None = None,
) -> str:
    """A live app: the viewer, DuckDB engine, the document's catalog and its media in one file.

    ``live`` is the browser's evaluation plan (``LiveManifest`` in
    ``ui/src/lib/components/rich/live-export/evaluate.ts``); ``media`` maps media keys to
    data URLs. ``tile_origin`` admits the online basemap the exporter opted into.
    """

    manifest = resolve_standalone_manifest(live=True)
    if manifest is None or not all(
        (manifest.directory / "engine" / name).is_file() for name in _LIVE_ENGINE_FILES.values()
    ):
        raise DeliverableRenderError("live_assets_unavailable")
    binaries = {
        element: base64.b64encode((manifest.directory / "engine" / name).read_bytes())
        for element, name in _LIVE_ENGINE_FILES.items()
    }
    binaries["cognis-live-catalog"] = base64.b64encode(gzip.compress(catalog, 9))
    embedded = "".join(
        f'  <script type="application/octet-stream" id="{element}">{value.decode("ascii")}</script>\n'
        for element, value in binaries.items()
    )
    return _document(
        row,
        manifest,
        csp=_LIVE_CSP.format(tiles=f" {tile_origin}" if tile_origin else ""),
        template_data={
            "payload": payload,
            "media": media,
            "themeFamily": theme_family,
            "live": live,
        },
        attributes='data-offline="true" data-live="true"',
        embedded=embedded,
    )


def _document(
    row: Any,
    manifest: StandaloneAssetManifest,
    *,
    csp: str,
    template_data: dict[str, Any],
    attributes: str,
    embedded: str = "",
) -> str:
    script = (manifest.directory / manifest.script).read_text(encoding="utf-8")
    styles = "\n".join(
        (manifest.directory / path).read_text(encoding="utf-8") for path in manifest.styles
    )
    # Trusted build output still must not terminate its HTML raw-text container.
    script = re.sub(r"</script", r"<\\/script", script, flags=re.IGNORECASE)
    styles = re.sub(r"</style", r"<\\/style", styles, flags=re.IGNORECASE)
    title = str(getattr(row, "title", "") or "Deliverable")
    data = html.escape(
        json.dumps(
            {
                "content": str(getattr(row, "content", "") or ""),
                "instanceId": str(getattr(row, "deliverable_id", "") or ""),
                "title": title,
                **template_data,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        quote=False,
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="{csp}">
  <title>{html.escape(title)}</title>
  <style>{styles}</style>
</head>
<body>
  <template id="cognis-deliverable-payload" {attributes}>{data}</template>
  <div id="cognis-deliverable-root"></div>
  <noscript>This publication requires JavaScript to render its content offline.</noscript>
{embedded}  <script>{script}</script>
</body>
</html>"""
