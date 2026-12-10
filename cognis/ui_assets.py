"""Helpers for locating and serving bundled UI assets.

Provides two mechanisms:
- ``SPAStaticFiles``: Starlette StaticFiles subclass with SPA fallback
  (used by ``app.mount``).
- ``SPAMiddleware``: ASGI middleware that serves the SPA *before* the
  FastAPI router runs, avoiding the problem where FastAPI's exception
  handlers intercept 404s before mounted sub-applications can respond.
"""

from __future__ import annotations

import mimetypes
import re
import zlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from cognis import json_codec as json

STANDALONE_ASSET_URL_PREFIX = "/api/v1/deliverables/standalone-assets"
_STANDALONE_ENTRY_KEY = "src/standalone.ts"
_VITE_HASHED_ASSET = re.compile(r".*-[A-Za-z0-9_-]{8}\.[A-Za-z0-9]+$")


@dataclass(frozen=True)
class StandaloneAssetManifest:
    """Resolved standalone client entry and its directly loaded styles."""

    directory: Path
    script: str
    styles: tuple[str, ...]
    chunks: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def lazy_chunk_assets(self, source: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Scripts and styles a dynamically imported module adds beyond the entry.

        Unknown sources and assets outside the build directory are skipped, so a shell
        never names a file the asset route would refuse.
        """

        def closure(key: str, seen: set[str]) -> set[str]:
            if key in seen or not isinstance(self.chunks.get(key), dict):
                return seen
            seen.add(key)
            imports = self.chunks[key].get("imports")
            for imported in imports if isinstance(imports, list) else []:
                if isinstance(imported, str):
                    closure(imported, seen)
            return seen

        loaded = closure(_STANDALONE_ENTRY_KEY, set())
        scripts: list[str] = []
        styles: list[str] = []
        for key in sorted(closure(source, set()) - loaded):
            chunk = self.chunks[key]
            file = chunk.get("file")
            if isinstance(file, str) and _resolve_confined_standalone_asset(self.directory, file):
                scripts.append(file)
            css = chunk.get("css")
            for style in css if isinstance(css, list) else []:
                if isinstance(style, str) and _resolve_confined_standalone_asset(
                    self.directory, style
                ):
                    styles.append(style)
        return tuple(scripts), tuple(styles)


def resolve_standalone_build_dir() -> Path | None:
    """Return the preferred standalone Vite build directory."""

    repo_dir = Path(__file__).resolve().parents[1] / "ui" / "standalone-build"
    if (repo_dir / ".vite" / "manifest.json").is_file():
        return repo_dir

    package_dir = Path(__file__).resolve().parent / "ui_dist" / "standalone"
    if (package_dir / ".vite" / "manifest.json").is_file():
        return package_dir

    return None


def resolve_standalone_manifest(
    *, offline: bool = False, live: bool = False
) -> StandaloneAssetManifest | None:
    """Resolve and validate the standalone Vite entry manifest.

    ``offline`` selects the single-file publication build, ``live`` the live app build;
    both are one script with embedded styles.
    """

    directory = resolve_standalone_build_dir()
    if directory is None:
        return None
    if live:
        directory, offline = directory / "live", True
    elif offline:
        directory = directory / "offline"
    raw = _load_standalone_manifest(directory)
    if not isinstance(raw, dict):
        return None
    entry = raw.get(_STANDALONE_ENTRY_KEY)
    if not isinstance(entry, dict) or entry.get("isEntry") is not True:
        return None
    script = entry.get("file")
    styles = entry.get("css", [])
    if offline and not styles:
        stylesheet = raw.get("style.css")
        styles = [stylesheet.get("file")] if isinstance(stylesheet, dict) else []
    if offline and not styles:
        return None
    if (
        not isinstance(script, str)
        or not isinstance(styles, list)
        or not all(isinstance(style, str) for style in styles)
    ):
        return None
    paths = (script, *styles)
    if any(_resolve_confined_standalone_asset(directory, path) is None for path in paths):
        return None
    return StandaloneAssetManifest(
        directory=directory, script=script, styles=tuple(styles), chunks=raw
    )


def standalone_asset_url(relative_path: str) -> str:
    """Return the same-origin URL for one standalone Vite asset."""

    return f"{STANDALONE_ASSET_URL_PREFIX}/{relative_path}"


def resolve_standalone_asset(
    relative_path: str,
    *,
    directory: Path | None = None,
) -> Path | None:
    """Resolve one manifest-listed standalone asset without allowing traversal."""

    build_dir = directory or resolve_standalone_build_dir()
    if build_dir is None:
        return None
    manifest = _load_standalone_manifest(build_dir)
    if manifest is None or relative_path not in _standalone_manifest_assets(manifest):
        return None
    return _resolve_confined_standalone_asset(build_dir, relative_path)


def _load_standalone_manifest(directory: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads((directory / ".vite" / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _standalone_manifest_assets(manifest: dict[str, Any]) -> set[str]:
    assets: set[str] = set()
    for item in manifest.values():
        if not isinstance(item, dict):
            continue
        file = item.get("file")
        if isinstance(file, str):
            assets.add(file)
        for key in ("css", "assets"):
            values = item.get(key)
            if isinstance(values, list):
                assets.update(value for value in values if isinstance(value, str))
    return assets


def _resolve_confined_standalone_asset(directory: Path, relative_path: str) -> Path | None:
    if not relative_path or "\\" in relative_path:
        return None
    parts = Path(relative_path).parts
    if any(part in {"", ".", ".."} for part in parts) or parts[0] != "assets":
        return None
    if _VITE_HASHED_ASSET.fullmatch(parts[-1]) is None:
        return None
    try:
        resolved = (directory / relative_path).resolve()
        resolved.relative_to(directory.resolve())
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_file() else None


def resolve_ui_build_dir() -> Path | None:
    """Return the preferred built UI directory if bundled assets exist."""

    repo_dir = Path(__file__).resolve().parents[1] / "ui" / "build"
    if (repo_dir / "index.html").exists():
        return repo_dir

    package_dir = Path(__file__).resolve().parent / "ui_dist"
    if (package_dir / "index.html").exists():
        return package_dir

    return None


# Prefixes that should always be handled by the FastAPI router, never
# by the SPA middleware.
_API_PREFIXES = ("/api/", "/api", "/v1/", "/.well-known/")
# A short comment-link token opens the public reader in the app.
_SHORT_SHARE_PATH = re.compile(r"/s/[0-9A-Za-z]{22}/?")
_SHARE_PATH = re.compile(r"/s/[A-Za-z0-9_-]+/?")


def _app_serves_share_link(path: str, scope: Scope) -> bool:
    """Signed /s/ links resolve on the server, except for a browser with a session.

    A signed-in browser gets the app, which opens the reader's own view when they may
    read the document and the public target otherwise.
    """
    if not path.startswith("/s/") or _SHORT_SHARE_PATH.fullmatch(path):
        return False
    if _SHARE_PATH.fullmatch(path) is None:
        return True
    if b"public=" in scope.get("query_string", b""):
        # The app sends a signed link back here when the session turned out expired.
        return True
    headers = Headers(scope=scope)
    signed_in = "cognis_session=" in headers.get("cookie", "")
    return not (signed_in and "text/html" in headers.get("accept", ""))


def _cache_control_for_path(path: Path, relative_path: str) -> str | None:
    """Return explicit cache policy for bundled UI assets."""

    normalized = relative_path.lstrip("/")
    if normalized == "service-worker.js" or path.suffix == ".html":
        return "no-cache"
    if normalized.startswith("_app/immutable/"):
        return "public, max-age=31536000, immutable"
    return None


# ``ui/scripts/precompress-build.mjs`` writes one Brotli sidecar per compressible
# file. Clients without Brotli (plain-HTTP browsers) get gzip compressed while
# streaming; the sidecar's presence marks a file as worth compressing.
_BROTLI_SUFFIX = ".br"
_GZIP_LEVEL = 6
_GZIP_CHUNK_SIZE = 64 * 1024


def _accepted_encodings(accept_encoding: str) -> set[str]:
    accepted: set[str] = set()
    for part in accept_encoding.split(","):
        token, _, params = part.strip().partition(";")
        token = token.strip().lower()
        if not token:
            continue
        quality = params.strip().lower()
        if quality.startswith("q="):
            try:
                if float(quality[2:]) <= 0:
                    continue
            except ValueError:
                continue
        accepted.add(token)
    return accepted


async def _gzip_file_chunks(path: Path) -> AsyncIterator[bytes]:
    compressor = zlib.compressobj(_GZIP_LEVEL, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    async with await anyio.open_file(path, "rb") as handle:
        while chunk := await handle.read(_GZIP_CHUNK_SIZE):
            compressed = await anyio.to_thread.run_sync(compressor.compress, chunk)
            if compressed:
                yield compressed
    yield compressor.flush()


def _file_response(
    path: Path,
    *,
    media_type: str,
    relative_path: str,
    accept_encoding: str = "",
) -> Response:
    """Serve *path* as Brotli sidecar, streamed gzip or identity bytes.

    ``accept_encoding`` is empty for HEAD and Range requests, which describe
    the identity file.
    """

    headers: dict[str, str] = {}
    cache_control = _cache_control_for_path(path, relative_path)
    if cache_control:
        headers["Cache-Control"] = cache_control
    sidecar = path.with_name(path.name + _BROTLI_SUFFIX)
    if not sidecar.is_file():
        return FileResponse(path, media_type=media_type, headers=headers)
    headers["Vary"] = "Accept-Encoding"
    accepted = _accepted_encodings(accept_encoding)
    if "br" in accepted:
        headers["Content-Encoding"] = "br"
        return FileResponse(sidecar, media_type=media_type, headers=headers)
    if "gzip" in accepted:
        headers["Content-Encoding"] = "gzip"
        return StreamingResponse(_gzip_file_chunks(path), media_type=media_type, headers=headers)
    return FileResponse(path, media_type=media_type, headers=headers)


class SPAMiddleware:
    """ASGI middleware that serves the SPA for non-API GET/HEAD requests.

    For requests whose path does NOT start with ``/api/``, ``/v1/`` or
    ``/.well-known/``, the middleware tries to serve a matching static
    file from *directory*.  If no file is found and the path has no file
    extension, ``index.html`` is served (SPA client-side routing).

    All other requests (API calls, WebSocket upgrades, POST/PUT/…) pass
    straight through to the inner application.
    """

    def __init__(self, app: ASGIApp, *, directory: Path) -> None:
        self.app = app
        self.directory = directory

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "/")

        # Let the FastAPI router handle API and well-known routes.
        if any(path.startswith(prefix) for prefix in _API_PREFIXES) or _app_serves_share_link(
            path, scope
        ):
            await self.app(scope, receive, send)
            return

        method: str = scope.get("method", "GET")
        if method not in {"GET", "HEAD"}:
            await self.app(scope, receive, send)
            return

        # Try to serve a static file. HEAD and Range requests always use
        # identity bytes so lengths and byte offsets keep their uncompressed
        # meaning.
        request_headers = Headers(scope=scope)
        identity_only = method == "HEAD" or "range" in request_headers
        accept_encoding = "" if identity_only else request_headers.get("accept-encoding", "")
        response = self._resolve_file(path, accept_encoding=accept_encoding)
        if response is not None:
            await response(scope, receive, send)
            return

        # No static file found — fall through to the app router so that
        # any remaining non-SPA routes (e.g. root health redirect) still
        # work.  Only serve index.html for paths that look like SPA
        # routes (no file extension).
        if "." not in Path(path).name:
            index = self.directory / "index.html"
            if index.is_file():
                response = _file_response(
                    index,
                    media_type="text/html",
                    relative_path="index.html",
                    accept_encoding=accept_encoding,
                )
                if path.startswith("/s/"):
                    # The path holds a bearer token; keep it out of every referrer.
                    response.headers["Referrer-Policy"] = "no-referrer"
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)

    def _resolve_file(self, path: str, *, accept_encoding: str = "") -> Response | None:
        """Try to find a static file for the given URL path."""

        # Normalise: strip leading slash, reject path traversal.
        relative = path.lstrip("/")
        if not relative:
            # Root — serve index.html.
            index = self.directory / "index.html"
            return (
                _file_response(
                    index,
                    media_type="text/html",
                    relative_path="index.html",
                    accept_encoding=accept_encoding,
                )
                if index.is_file()
                else None
            )

        # Security: reject anything that escapes the build directory.
        try:
            resolved = (self.directory / relative).resolve()
            if not str(resolved).startswith(str(self.directory.resolve())):
                return None
        except (ValueError, OSError):
            return None

        # Exact file match (e.g. /favicon.svg, /_app/immutable/…).
        if resolved.is_file():
            media_type = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
            return _file_response(
                resolved,
                media_type=media_type,
                relative_path=relative,
                accept_encoding=accept_encoding,
            )

        # SvelteKit adapter-static generates <route>.html files
        # (e.g. setup.html for /setup).
        html_path = self.directory / f"{relative}.html"
        if html_path.is_file():
            return _file_response(
                html_path,
                media_type="text/html",
                relative_path=f"{relative}.html",
                accept_encoding=accept_encoding,
            )

        # Try <route>/index.html (directory index).
        dir_index = self.directory / relative / "index.html"
        if dir_index.is_file():
            return _file_response(
                dir_index,
                media_type="text/html",
                relative_path=f"{relative}/index.html",
                accept_encoding=accept_encoding,
            )

        return None
