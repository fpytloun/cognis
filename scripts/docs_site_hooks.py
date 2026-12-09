"""MkDocs hooks for the public documentation site (see mkdocs.yml).

- Relative links to repository content that the site does not publish
  (specifications, deployment files, contributor guides) point to GitHub,
  the same rule the in-app docs apply.
- The showcase gallery is rendered from docs/showcase/apps.yml. Live-app exports are release
  assets that the docs workflow downloads into docs/showcase/live/ before the build.
- The brand mark and licensed reader fonts are served from ui/ without copies in docs/.
"""

from __future__ import annotations

import html
import posixpath
import re
from importlib.resources import files as package_files
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import yaml
from mkdocs.config.defaults import MkDocsConfig
from mkdocs.exceptions import PluginError
from mkdocs.structure.files import File, Files
from mkdocs.structure.pages import Page
from selectolax.lexbor import LexborHTMLParser, LexborNode

GITHUB_URL = "https://github.com/cognisrun/cognis"
BRAND_MARK = "brand/cognis-mark-color.svg"
READER_FONTS = "lib/components/rich/fonts"
FONT_ASSETS = ("archivo.woff2", "jetbrains-mono.woff2", "Archivo-OFL.txt", "JetBrainsMono-OFL.txt")
CHANGELOG_URL = f"{GITHUB_URL}/blob/main/CHANGELOG.md"
GALLERY_PAGE = "showcase/index.md"
GALLERY_MARKER = "<!-- showcase-gallery -->"
GALLERY_DATA = "showcase/apps.yml"

# Markdown link/image targets and raw HTML src/href attributes.
_MARKDOWN_TARGET = re.compile(r"(\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")
_HTML_TARGET = re.compile(r"""(\b(?:src|href)=")([^"]+)(")""")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")

_repo_root = Path()


def on_config(config: MkDocsConfig) -> MkDocsConfig:
    """Remember the repository root (the directory of mkdocs.yml)."""

    global _repo_root
    _repo_root = Path(config.config_file_path).resolve().parent
    return config


def on_files(files: Files, config: MkDocsConfig) -> Files:
    """Publish the brand mark and the exact fonts and licences shipped by the reader."""

    files.append(
        File.generated(
            config,
            BRAND_MARK,
            abs_src_path=str(_repo_root / "ui" / "static" / BRAND_MARK),
        )
    )
    for name in FONT_ASSETS:
        files.append(
            File.generated(
                config,
                f"assets/site/fonts/{name}",
                abs_src_path=str(_repo_root / "ui" / "src" / READER_FONTS / name),
            )
        )
    notice = package_files("mkdocs_glightbox").joinpath("glightbox/LICENSE.md")
    files.append(
        File.generated(config, "assets/site/GLightbox-LICENSE.txt", content=notice.read_bytes())
    )
    return files


def on_page_markdown(markdown: str, page: Page, config: MkDocsConfig, files: Files) -> str:
    """Rewrite unpublished repository links and render the showcase gallery."""

    source = page.file.src_uri

    def rewrite(match: re.Match[str]) -> str:
        return (
            match.group(1) + _site_or_github_target(source, match.group(2), files) + match.group(3)
        )

    markdown = _MARKDOWN_TARGET.sub(rewrite, markdown)
    markdown = _HTML_TARGET.sub(rewrite, markdown)
    if source == GALLERY_PAGE:
        if GALLERY_MARKER not in markdown:
            raise PluginError(f"{GALLERY_PAGE} lacks the {GALLERY_MARKER} marker")
        markdown = markdown.replace(GALLERY_MARKER, _render_gallery(Path(config.docs_dir), files))
    return markdown


def on_page_content(content: str, page: Page, config: MkDocsConfig, files: Files) -> str:
    """Set new-tab attributes on content links leaving the docs reader."""
    site = urlsplit(config.site_url)
    prefix = site.path.rstrip("/") + "/"
    base = urljoin(config.site_url, page.url)
    body = LexborHTMLParser(content).body
    for anchor in body.css("a[href]"):
        href = anchor.attrs["href"].strip()
        if not href or href.startswith("#"):
            continue
        url = urlsplit(urljoin(base, href))
        demo = url.path.endswith(".html") and url.path.startswith(
            (prefix + "showcase/apps/", prefix + "showcase/live/")
        )
        within_site = url.netloc == site.netloc and (
            url.path == prefix.rstrip("/") or url.path.startswith(prefix)
        )
        if url.scheme in ("http", "https") and (not within_site or demo):
            _new_tab(anchor)
    return body.inner_html


def _new_tab(anchor: LexborNode) -> None:
    rel = dict.fromkeys(anchor.attrs.get("rel", "").split())
    rel.pop("opener", None)
    anchor.attrs["target"] = "_blank"
    rel["noopener"] = None
    anchor.attrs["rel"] = " ".join(rel)


def _site_chrome(output: str, repo_url: str | None, edit_url: str | None = None) -> str:
    tree = LexborHTMLParser(output)
    if viewport := tree.css_first('head meta[name="viewport"]'):
        viewport.attrs["content"] += ",viewport-fit=cover"
        # Material initially renders its light palette; its script takes over on load.
        tag = tree.create_node("meta")
        tag.attrs["name"] = "theme-color"
        tag.attrs["content"] = "#f9f9fa"
        tag.attrs["id"] = "docs-theme-color"
        viewport.insert_after(tag)
    for anchor in tree.css(
        "a.md-source[href], a.md-tabs__link[href], a.md-nav__link[href], a.md-content__button[href]"
    ):
        href = anchor.attrs["href"]
        if href in (repo_url, CHANGELOG_URL, edit_url):
            _new_tab(anchor)
    return tree.html


def on_post_page(output: str, page: Page, config: MkDocsConfig) -> str:
    """Set browser chrome metadata and mark project-owned links from the template."""
    return _site_chrome(output, config.repo_url, page.edit_url)


def on_post_template(output: str, template_name: str, config: MkDocsConfig) -> str:
    """Apply the same chrome pass to Material's error page."""
    return _site_chrome(output, config.repo_url) if template_name == "404.html" else output


def _site_or_github_target(source: str, target: str, files: Files) -> str:
    if target.startswith(("#", "/")) or _SCHEME.match(target):
        return target
    path, hash_mark, fragment = target.partition("#")
    if not path:
        return target
    site_path = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
    published = None if site_path.startswith("..") else files.get_file_from_path(site_path)
    if published is not None and not published.inclusion.is_excluded():
        return target
    repo_path = posixpath.normpath(posixpath.join("docs", posixpath.dirname(source), path))
    if repo_path.startswith(".."):
        return target
    local = _repo_root / repo_path
    if local.is_dir():
        return f"{GITHUB_URL}/tree/main/{repo_path}"
    if local.is_file():
        return f"{GITHUB_URL}/blob/main/{repo_path}{hash_mark}{fragment}"
    # Leave genuinely broken links alone so strict validation reports them.
    return target


def _render_gallery(docs_dir: Path, files: Files) -> str:
    data = yaml.safe_load((docs_dir / GALLERY_DATA).read_text(encoding="utf-8")) or {}
    apps: list[dict[str, Any]] = data.get("apps") or []
    if not apps:
        return (
            '!!! info "Demos are on their way"\n\n'
            "    The first interactive demos will appear here shortly.\n"
        )
    cards = ['<div class="grid cards showcase-gallery" markdown>', ""]
    for index, app in enumerate(apps):
        title = _required_text(app, "title", index)
        description = _required_text(app, "description", index)
        # `file` is the small static snapshot, `live` the full live-app export. At least one is
        # required; the live files are downloaded into docs/showcase/live/ before the build.
        file = app.get("file")
        live = app.get("live")
        if not file and not live:
            raise PluginError(f"{GALLERY_DATA} entry {index + 1} needs a 'file' or a 'live' entry")
        live_href = f"live/{live}" if live else None
        if live_href:
            _require_file(files, f"showcase/{live_href}", index)
        href = f"apps/{file}" if file else live_href
        if file:
            _require_file(files, f"showcase/{href}", index)
        screenshot = app.get("screenshot")
        if screenshot:
            _require_file(files, f"showcase/{screenshot}", index)
            cards.append(
                f"-   [![{html.escape(title)}]({screenshot}){{ .off-glb loading=lazy }}]({href})"
            )
            cards.append("")
            cards.append(f"    **[{title}]({href})**")
        else:
            cards.append(f"-   **[{title}]({href})**")
        cards.extend(["", f"    {description}", ""])
        if live_href:
            megabytes = round((docs_dir / "showcase" / live_href).stat().st_size / 1_000_000)
            links = f"    **[Live app]({live_href})**, about {megabytes} MB, runs entirely in your browser"
            if file:
                links += f" · [Snapshot]({href})"
            cards.extend([links, ""])
    cards.append("</div>")
    return "\n".join(cards) + "\n"


def _required_text(app: dict[str, Any], key: str, index: int) -> str:
    value = app.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PluginError(f"{GALLERY_DATA} entry {index + 1} needs a non-empty '{key}'")
    return value.strip()


def _require_file(files: Files, site_path: str, index: int) -> None:
    file = files.get_file_from_path(site_path)
    if file is None or file.inclusion.is_excluded():
        raise PluginError(f"{GALLERY_DATA} entry {index + 1} references missing docs/{site_path}")
