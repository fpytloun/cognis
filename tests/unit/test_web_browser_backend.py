"""Tests for the browser fetch backend and auto-fallback wiring."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from cognis.models.tool import ToolResult
from cognis.tools.executor.browser.manager import BROWSER_MANAGER_KEY, BrowserManager
from cognis.tools.executor.web.backends import (
    BrowserFetchBackend,
    available_fetch_backends,
    available_search_backends,
    get_browser_fetch_backend,
    get_headed_browser_fetch_backend,
    get_preferred_browser_fetch_backend,
    resolve_fetch_backend,
    resolve_search_backend,
)
from cognis.tools.executor.web.backends.browser import _classify_browser_extract_quality

# ---------------------------------------------------------------------------
# Resolver split between search and fetch axes
# ---------------------------------------------------------------------------


def test_resolve_fetch_picks_split_key_over_legacy() -> None:
    metadata = {
        "web_backend": "tavily",
        "web_search_backend": "tavily",
        "web_fetch_backend": "direct",
        "web_secrets": {"tavily_api_key": "k"},
    }
    backend = resolve_fetch_backend(metadata)
    assert type(backend).__name__ == "DirectBackend"


def test_resolve_search_picks_split_key_over_legacy() -> None:
    metadata = {
        "web_backend": "direct",
        "web_search_backend": "brave",
        "web_fetch_backend": "direct",
        "web_secrets": {"brave_api_key": "k"},
    }
    backend = resolve_search_backend(metadata)
    assert type(backend).__name__ == "BraveBackend"


def test_resolve_search_falls_back_to_legacy_when_split_missing() -> None:
    metadata = {
        "web_backend": "tavily",
        "web_secrets": {"tavily_api_key": "k"},
    }
    backend = resolve_search_backend(metadata)
    assert type(backend).__name__ == "TavilyBackend"


def test_resolve_fetch_brave_falls_back_to_direct() -> None:
    metadata = {
        "web_fetch_backend": "brave",
        "web_secrets": {"brave_api_key": "k"},
    }
    backend = resolve_fetch_backend(metadata)
    # Brave has no fetch; fall through to direct.
    assert type(backend).__name__ == "DirectBackend"


def test_available_fetch_backends_includes_browser_when_manager_present() -> None:
    metadata = {BROWSER_MANAGER_KEY: BrowserManager(enabled=True)}
    fetch = available_fetch_backends(metadata)
    assert "browser" in fetch


def test_available_fetch_backends_omits_browser_when_manager_disabled() -> None:
    metadata = {BROWSER_MANAGER_KEY: BrowserManager(enabled=False)}
    fetch = available_fetch_backends(metadata)
    assert "browser" not in fetch


def test_available_search_backends_includes_searxng_when_url_set() -> None:
    metadata = {"web_searxng_url": "http://localhost:8888"}
    search = available_search_backends(metadata)
    assert "searxng" in search


# ---------------------------------------------------------------------------
# BrowserFetchBackend
# ---------------------------------------------------------------------------


class _FakePage:
    def __init__(self, html: str, *, url: str = "https://example.com") -> None:
        self._html = html
        self.url = url
        self.wait_for_function_calls = 0
        self.goto_calls: list[dict[str, Any]] = []
        self.evaluate_calls = 0

    async def content(self) -> str:
        return self._html

    async def wait_for_function(self, *_args: Any, **_kwargs: Any) -> None:
        self.wait_for_function_calls += 1

    async def evaluate(self, *_args: Any, **_kwargs: Any) -> bool:
        self.evaluate_calls += 1
        return False

    async def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append({"url": url, **kwargs})
        self.url = url


class _FakeSession:
    def __init__(
        self,
        html: str,
        *,
        url: str = "https://example.com",
        navigation_status: int | None = None,
    ) -> None:
        self.page = _FakePage(html, url=url)
        self.navigation_url = url
        self.navigation_status = navigation_status
        self.navigation_ok = navigation_status is None or navigation_status < 400


class _FakeManager:
    def __init__(
        self,
        *,
        html: str = "<html><body><h1>OK</h1><p>content</p></body></html>",
        max_sessions: int = 4,
        raise_on_open: Exception | None = None,
        navigation_status: int | None = None,
    ) -> None:
        self._html = html
        self.max_sessions = max_sessions
        self._raise = raise_on_open
        self._navigation_status = navigation_status
        self.opened: list[dict[str, Any]] = []
        self.closed: list[str] = []

    async def open_session(
        self,
        *,
        session_id: str,
        url: str,
        headless: bool = True,
        profile_mode: str = "default",
        wait_for_slot: bool = False,
        wait_timeout_seconds: float = 30.0,
        **extra: Any,
    ) -> Any:
        self.opened.append(
            {
                "session_id": session_id,
                "url": url,
                "headless": headless,
                "profile_mode": profile_mode,
                "wait_for_slot": wait_for_slot,
                "wait_timeout_seconds": wait_timeout_seconds,
                **extra,
            }
        )
        if self._raise is not None:
            raise self._raise
        return _FakeSession(
            self._html,
            url=url,
            navigation_status=self._navigation_status,
        )

    async def close_session(self, session_id: str, **_kwargs: Any) -> None:
        self.closed.append(session_id)

    def record_navigation_response(
        self,
        session: Any,
        response: Any | None,
        *,
        requested_url: str,
    ) -> None:
        session.navigation_url = str(getattr(response, "url", "") or requested_url)
        session.navigation_status = getattr(response, "status", None)
        session.navigation_ok = getattr(response, "ok", None)


class _ConsentRedirectPage(_FakePage):
    def __init__(self, *, goto_status: int = 200) -> None:
        super().__init__(
            "<html><body><h1>Ochrana osobních údajů</h1>"
            "<button>Rozumím a souhlasím</button></body></html>",
            url="https://heureka.group/cs/podminky-pouzivani/ochrana-osobnich-udaju",
        )
        self.goto_status = goto_status

    async def evaluate(self, *_args: Any, **_kwargs: Any) -> bool:
        self.evaluate_calls += 1
        return True

    async def goto(self, url: str, **kwargs: Any) -> Any:
        await super().goto(url, **kwargs)
        self._html = (
            "<html><body><h1>HiPP BIO Snackie</h1><p>Product content loaded.</p></body></html>"
        )
        return SimpleNamespace(url=url, status=self.goto_status, ok=self.goto_status < 400)


class _ConsentRedirectSession:
    def __init__(self, *, goto_status: int = 200) -> None:
        self.page = _ConsentRedirectPage(goto_status=goto_status)
        self.navigation_url: str | None = None
        self.navigation_status: int | None = None
        self.navigation_ok: bool | None = None


class _ConsentRedirectManager(_FakeManager):
    def __init__(self, *, goto_status: int = 200) -> None:
        super().__init__()
        self.goto_status = goto_status
        self.session: _ConsentRedirectSession | None = None

    async def open_session(self, **kwargs: Any) -> Any:
        self.opened.append(kwargs)
        self.session = _ConsentRedirectSession(goto_status=self.goto_status)
        return self.session


class _StickyConsentPage(_ConsentRedirectPage):
    def __init__(self) -> None:
        super().__init__()
        self.clicks = 0

    async def evaluate(self, *_args: Any, **_kwargs: Any) -> bool:
        self.evaluate_calls += 1
        self.clicks += 1
        if self.clicks >= 2:
            self.url = "https://shop.example/product"
        return True

    async def goto(self, _url: str, **_kwargs: Any) -> Any:
        if self.clicks < 2:
            self.url = "https://cmp.example/consent"
            return SimpleNamespace(url=self.url, status=200, ok=True)
        self.url = "https://shop.example/product"
        return SimpleNamespace(url=self.url, status=200, ok=True)


@pytest.mark.asyncio
async def test_consent_redirect_retries_within_same_fetch_attempt() -> None:
    manager = _FakeManager()
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]
    page = _StickyConsentPage()
    page.url = "https://cmp.example/consent"
    session = SimpleNamespace(
        page=page,
        navigation_url=page.url,
        navigation_status=200,
        navigation_ok=True,
    )

    recovered = await backend._recover_consent_redirect(  # noqa: SLF001
        session,
        requested_url="https://shop.example/product",
    )
    assert recovered is True
    assert page.clicks == 2
    assert page.url == "https://shop.example/product"


@pytest.mark.asyncio
async def test_consent_redirect_rejects_wrong_final_page() -> None:
    manager = _FakeManager()
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]
    page = _StickyConsentPage()
    page.url = "https://cmp.example/consent"

    async def _wrong_goto(_url: str, **_kwargs: Any) -> Any:
        page.url = "https://shop.example/"
        return SimpleNamespace(url=page.url, status=200, ok=True)

    page.goto = _wrong_goto  # type: ignore[method-assign]
    session = SimpleNamespace(
        page=page,
        navigation_url=page.url,
        navigation_status=200,
        navigation_ok=True,
    )

    recovered = await backend._recover_consent_redirect(  # noqa: SLF001
        session,
        requested_url="https://shop.example/product",
    )
    assert recovered is False
    assert page.url == "https://shop.example/"


@pytest.mark.asyncio
async def test_browser_fetch_fails_when_consent_recovery_ends_on_wrong_page() -> None:
    class _WrongConsentManager(_FakeManager):
        async def open_session(self, **kwargs: Any) -> Any:
            self.opened.append(kwargs)
            page = _StickyConsentPage()
            page.url = "https://cmp.example/consent"

            async def _wrong_goto(_url: str, **_kwargs: Any) -> Any:
                page.url = "https://shop.example/"
                return SimpleNamespace(url=page.url, status=200, ok=True)

            page.goto = _wrong_goto  # type: ignore[method-assign]
            return SimpleNamespace(
                page=page,
                navigation_url=page.url,
                navigation_status=200,
                navigation_ok=True,
            )

    backend = BrowserFetchBackend(_WrongConsentManager())  # type: ignore[arg-type]
    result = await backend.fetch("https://shop.example/product")
    assert result.is_error is True
    assert result.metadata["browser_failure_category"] == "consent_redirect"
    assert result.metadata["final_url"] == "https://shop.example/"


def test_consent_navigation_preserves_material_query_parameters() -> None:
    from cognis.tools.executor.web.backends.browser import _consent_navigation_matches

    assert (
        _consent_navigation_matches(
            "https://shop.example/search?q=phone&utm_source=test",
            "https://shop.example/search?q=phone",
        )
        is True
    )
    assert (
        _consent_navigation_matches(
            "https://shop.example/search?q=phone",
            "https://shop.example/search",
        )
        is False
    )


@pytest.mark.asyncio
async def test_browser_fetch_returns_markdown_via_trafilatura() -> None:
    manager = _FakeManager(html="<html><body><h1>Headline</h1><p>Body text here.</p></body></html>")
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]
    result = await backend.fetch("https://example.com", output_format="markdown")
    assert not result.is_error
    assert "Headline" in result.output or "headline" in result.output.lower()
    assert manager.opened[0]["wait_for_slot"] is True
    assert manager.opened[0]["headless"] is True
    assert manager.opened[0]["lifecycle"] == "ephemeral"
    assert manager.opened[0]["profile_mode"] == "persistent_local"
    assert manager.opened[0]["profile_id"].startswith("web-fetch-")
    assert manager.opened[0]["owner"].user_email == "anonymous"
    assert manager.opened[0]["navigation_timeout_seconds"] == 60.0
    assert manager.opened[0]["wait_until"] == "domcontentloaded"
    assert manager.opened[0]["network_idle_after_dom_seconds"] == 3.0
    assert manager.closed == [manager.opened[0]["session_id"]]
    assert (result.metadata or {}).get("browser_fetch") is True


@pytest.mark.asyncio
async def test_browser_fetch_passes_navigation_settings() -> None:
    manager = _FakeManager(html="<html><body><h1>Headline</h1><p>Body text here.</p></body></html>")
    backend = BrowserFetchBackend(
        manager,  # type: ignore[arg-type]
        navigation_timeout_seconds=75,
        wait_until="load",
        network_idle_after_dom_seconds=0,
    )

    await backend.fetch("https://example.com")

    assert manager.opened[0]["navigation_timeout_seconds"] == 75
    assert manager.opened[0]["wait_until"] == "load"
    assert manager.opened[0]["network_idle_after_dom_seconds"] == 0


def test_classify_browser_extract_quality_flags_empty_block() -> None:
    signal = _classify_browser_extract_quality(
        {"extractor": "empty", "extraction_score": 0.0, "title": "reuters.com"},
        "",
    )
    assert signal == "empty_extraction"


def test_classify_browser_extract_quality_flags_interstitial() -> None:
    signal = _classify_browser_extract_quality(
        {"extractor": "readability", "extraction_score": 120.0},
        "Verify you are human before continuing. Cloudflare Turnstile challenge page.",
    )
    assert signal == "interstitial"


def test_access_denied_remains_blocked_despite_long_extractable_content() -> None:
    signal = _classify_browser_extract_quality(
        {
            "extractor": "trafilatura_recall",
            "extraction_score": 1200.0,
            "title": "Zugriff verweigert / Access denied",
            "url": "https://www.mobile.de/",
        },
        "Access denied. " + "Your request was rejected. Disable VPN or proxy and retry. " * 100,
        requested_url="https://www.mobile.de/",
        final_url="https://www.mobile.de/",
    )
    assert signal == "interstitial"


def test_access_denied_documentation_article_is_not_blocked() -> None:
    signal = _classify_browser_extract_quality(
        {
            "extractor": "trafilatura_recall",
            "extraction_score": 1200.0,
            "title": "Troubleshooting access denied errors",
            "url": "https://docs.example/access-denied",
        },
        "This article explains why an access denied error can occur and how an "
        "administrator can update application permissions. " * 50,
        requested_url="https://docs.example/access-denied",
        final_url="https://docs.example/access-denied",
    )
    assert signal is None


def test_browser_fetch_profile_is_stable_per_user_and_hostname() -> None:
    backend = BrowserFetchBackend(_FakeManager())  # type: ignore[arg-type]
    owner_a = {
        "_browser_profile_owner": {
            "execution_scope_id": "scope-a",
            "user_email": "user@example.com",
        }
    }
    owner_b = {
        "_browser_profile_owner": {
            "execution_scope_id": "scope-b",
            "user_email": "other@example.com",
        }
    }
    profile_1, _ = backend._persistent_profile("https://shop.example/a", owner_a)  # noqa: SLF001
    profile_2, _ = backend._persistent_profile("https://shop.example/b", owner_a)  # noqa: SLF001
    other_user, _ = backend._persistent_profile("https://shop.example/a", owner_b)  # noqa: SLF001
    other_host, _ = backend._persistent_profile("https://other.example/a", owner_a)  # noqa: SLF001
    assert profile_1 == profile_2
    assert profile_1 != other_user
    assert profile_1 != other_host


@pytest.mark.asyncio
async def test_accessibility_consent_click_reaches_closed_shadow_control() -> None:
    class _Client:
        detached = False

        async def send(self, method: str, _params: Any = None) -> dict[str, Any]:
            if method == "Accessibility.getFullAXTree":
                return {
                    "nodes": [
                        {
                            "role": {"value": "button"},
                            "name": {"value": "Agree"},
                            "backendDOMNodeId": 22,
                        }
                    ]
                }
            assert method == "DOM.getBoxModel"
            return {"model": {"content": [10, 20, 110, 20, 110, 60, 10, 60]}}

        async def detach(self) -> None:
            self.detached = True

    class _Context:
        def __init__(self, client: _Client) -> None:
            self.client = client

        async def new_cdp_session(self, _page: Any) -> _Client:
            return self.client

    class _Mouse:
        def __init__(self) -> None:
            self.clicks: list[tuple[float, float]] = []

        async def move(self, _x: float, _y: float, **_kwargs: Any) -> None:
            return None

        async def click(self, x: float, y: float) -> None:
            self.clicks.append((x, y))

    client = _Client()
    page = SimpleNamespace(context=_Context(client), mouse=_Mouse())
    backend = BrowserFetchBackend(_FakeManager())  # type: ignore[arg-type]

    assert await backend._click_accessible_consent(page) is True  # noqa: SLF001
    assert page.mouse.clicks == [(60.0, 40.0)]
    assert client.detached is True


@pytest.mark.asyncio
async def test_browser_challenge_waits_for_real_content_before_http_rejection() -> None:
    class _ChallengePage:
        url = "https://shop.example/"

        def __init__(self) -> None:
            self.snapshots = [
                {
                    "title": "Just a moment...",
                    "text": "Checking your browser. Please wait for verification.",
                },
                {
                    "title": "Shop",
                    "text": (
                        "Current products and prices are ready for comparison. "
                        "The catalog contains complete descriptions, availability, and offers."
                    ),
                },
            ]
            self.goto_calls = 0

        async def evaluate(self, _script: str) -> dict[str, str]:
            return self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]

        async def goto(self, *_args: Any, **_kwargs: Any) -> None:
            self.goto_calls += 1

    page = _ChallengePage()
    session = SimpleNamespace(page=page)
    backend = BrowserFetchBackend(_FakeManager())  # type: ignore[arg-type]

    attempted, resolved = await backend._resolve_browser_challenge(  # noqa: SLF001
        session,
        requested_url=page.url,
    )
    assert (attempted, resolved) == (True, True)
    assert page.goto_calls == 0


@pytest.mark.asyncio
async def test_blank_initial_403_gets_bounded_challenge_transition_wait() -> None:
    class _SilentChallengePage:
        url = "https://shop.example/"

        def __init__(self) -> None:
            self.calls = 0
            self.session: Any = None

        async def evaluate(self, _script: str) -> dict[str, str]:
            self.calls += 1
            if self.calls == 1:
                return {"title": "", "text": ""}
            self.session.navigation_status = 200
            return {
                "title": "Shop",
                "text": (
                    "Products are now available after the silent browser verification "
                    "completed and replaced the initial response."
                ),
            }

        async def goto(self, *_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("transition should resolve without an explicit reload")

    page = _SilentChallengePage()
    session = SimpleNamespace(page=page, navigation_status=403)
    page.session = session
    backend = BrowserFetchBackend(_FakeManager())  # type: ignore[arg-type]

    attempted, resolved = await backend._resolve_browser_challenge(  # noqa: SLF001
        session,
        requested_url=page.url,
    )
    assert (attempted, resolved) == (True, True)


@pytest.mark.asyncio
async def test_inline_consent_requires_dialog_scope() -> None:
    class _Page:
        async def evaluate(self, _script: str) -> list[dict[str, Any]]:
            return [
                {
                    "text": (
                        "Newsletter signup: Continue to receive offers from our partners. "
                        "By continuing, you agree to our privacy policy."
                    ),
                    "strongScope": False,
                }
            ]

    backend = BrowserFetchBackend(_FakeManager())  # type: ignore[arg-type]
    assert await backend._page_has_consent_context(_Page()) is False  # noqa: SLF001


def test_consent_disabled_domain_matches_subdomains() -> None:
    manager = _FakeManager()
    manager.auto_consent_disabled_domains = ["example.com"]
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]
    assert backend._consent_disabled("https://shop.example.com/") is True  # noqa: SLF001
    assert backend._consent_disabled("https://other.test/") is False  # noqa: SLF001


def test_classify_browser_extract_quality_flags_ebay_error_page() -> None:
    signal = _classify_browser_extract_quality(
        {
            "extractor": "trafilatura_recall",
            "extraction_score": 20.5,
            "title": "Error Page | eBay",
        },
        (
            "SORRY Something went wrong on our end. "
            "Please go back and try again or go to eBay Homepage."
        ),
    )
    assert signal == "provider_error_page"


def test_classify_browser_extract_quality_allows_short_status_page() -> None:
    signal = _classify_browser_extract_quality(
        {
            "extractor": "trafilatura_precision",
            "extraction_score": 50.0,
            "title": "Service status",
        },
        "The reporting API is temporarily unavailable during scheduled maintenance.",
    )
    assert signal is None


def test_classify_browser_extract_quality_flags_cloudflare_challenge() -> None:
    signal = _classify_browser_extract_quality(
        {"extractor": "html", "extraction_score": 120.0, "title": "Just a moment..."},
        "Checking if the site connection is secure. Cloudflare Ray ID: 1234",
    )
    assert signal == "interstitial"


def test_classify_browser_extract_quality_ignores_normal_cloudflare_scripts() -> None:
    content = " ".join(
        [
            "<html><head><title>Hipp | notino.cz</title></head><body>",
            "<h1>Hipp</h1><h2>Babysanft Sensitive</h2>",
            "<p>ochranny krem na kazdodenni peci o zadecek 75 ml</p>",
            "<script src='/googletaggatewayall/UwLjdStQR3wE5nf'></script>",
            "<script>window.cloudflareAnalytics = true;</script>",
            "</body></html>",
        ]
    )

    signal = _classify_browser_extract_quality(
        {"extractor": "html", "extraction_score": 4952.0, "title": "Hipp | notino.cz"},
        content,
    )

    assert signal is None


def test_classify_browser_extract_quality_ignores_drmax_turnstile_product_page() -> None:
    content = " ".join(
        [
            "<html><head><title>Hipp BIO SNACKIE 120 g | Dr. Max Lekarna</title>",
            '<meta name="description" content="Hipp BIO SNACKIE je ovocna kapsicka idealni pro aktivni deti.">',
            '<link rel="canonical" href="https://www.drmax.cz/hipp-bio-sport-hruska-pomer-mango-banan-ryze-120g">',
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"></script>',
            "</head><body><main><h1>Hipp BIO SNACKIE hruška-pomeranč-mango-banán-rýže 120 g</h1>",
            '<script type="application/ld+json">{"@context":"https://schema.org/","@type":"Product",',
            '"name":"Hipp BIO SNACKIE hruška-pomeranč-mango-banán-rýže 120 g"}</script>',
            "<p>Ovocna kapsicka pro deti od ukonceneho 1. roku.</p></main></body></html>",
        ]
    )

    signal = _classify_browser_extract_quality(
        {
            "extractor": "html",
            "extraction_score": 24598.0,
            "title": "Hipp BIO SNACKIE hruška-pomeranč-mango-banán-rýže 120 g | Dr. Max Lékárna",
            "description": "Hipp BIO SNACKIE je ovocna kapsicka idealni pro aktivni deti.",
        },
        content,
        requested_url="https://www.drmax.cz/hipp-bio-sport-hruska-pomer-mango-banan-ryze-120g",
        final_url="https://www.drmax.cz/hipp-bio-sport-hruska-pomer-mango-banan-ryze-120g",
    )

    assert signal is None


def test_classify_browser_extract_quality_flags_reddit_network_security_page() -> None:
    signal = _classify_browser_extract_quality(
        {"extractor": "trafilatura_recall", "extraction_score": 41.4},
        "You've been blocked by network security. File a ticket.",
        requested_url="https://www.reddit.com/r/quails/comments/t8r4dd/example/",
        final_url="https://www.reddit.com/r/quails/comments/t8r4dd/example/?js_challenge=1&token=abc",
    )

    assert signal == "interstitial"


def test_classify_browser_extract_quality_flags_datadome_captcha() -> None:
    signal = _classify_browser_extract_quality(
        {"extractor": "html", "extraction_score": 120.0},
        '<iframe title="DataDome CAPTCHA" src="https://geo.captcha-delivery.com/captcha/">',
    )
    assert signal == "interstitial"


def test_classify_browser_extract_quality_flags_multilingual_cookie_interstitial() -> None:
    signal = _classify_browser_extract_quality(
        {"extractor": "trafilatura_precision", "extraction_score": 120.0},
        " ".join(
            [
                "Provozovatel teto webove stranky pouziva cookies pro zajisteni funkcnosti.",
                "S vasim souhlasem take pro lepsi uzivatelsky zazitek a ochranu soukromi.",
                "Kliknutim na tlacitko Rozumim a souhlasim vyjadrite souhlas.",
                "Pouze nezbytne cookies odmitnou personalizaci a analytiku.",
            ]
            * 12
        ),
    )
    assert signal == "consent_interstitial"


def test_classify_browser_extract_quality_flags_cross_origin_consent_redirect() -> None:
    signal = _classify_browser_extract_quality(
        {"extractor": "trafilatura_precision", "extraction_score": 7000.0},
        "Ochrana osobních údajů na portálech Heureka Group a.s. Tento dokument popisuje GDPR.",
        requested_url="https://maso-zeleninove-prikrmy.heureka.cz/product/",
        final_url="https://heureka.group/cs/podminky-pouzivani/ochrana-osobnich-udaju",
    )
    assert signal == "consent_redirect"


def test_classify_browser_extract_quality_flags_same_origin_cookie_redirect() -> None:
    signal = _classify_browser_extract_quality(
        {"extractor": "readability", "extraction_score": 900.0, "title": "Prohlaseni o cookies"},
        "Tento dokument popisuje cookies, souhlas, privacy a gdpr pro tento web.",
        requested_url="https://www.drmax.cz/hipp-bio-sport-hruska-pomer-mango-banan-ryze-120g",
        final_url="https://www.drmax.cz/obecne/pouzivani-cookies",
    )
    assert signal == "consent_redirect"


def test_classify_browser_extract_quality_allows_same_origin_terms_page() -> None:
    content = " ".join(
        [
            "<html><head><title>Terms and conditions | Example</title>",
            '<meta name="description" content="Terms and conditions for Example purchases and services.">',
            '<link rel="canonical" href="https://example.com/terms-and-conditions">',
            "</head><body><main><h1>Terms and conditions</h1>",
            "<p>These terms describe product orders, delivery, refunds, and service conditions.</p>",
            "</main></body></html>",
        ]
    )

    signal = _classify_browser_extract_quality(
        {
            "extractor": "html",
            "extraction_score": 1200.0,
            "title": "Terms and conditions | Example",
            "description": "Terms and conditions for Example purchases and services.",
        },
        content,
        requested_url="https://example.com/legal",
        final_url="https://example.com/terms-and-conditions",
    )

    assert signal is None


def test_classify_browser_extract_quality_allows_same_origin_privacy_page() -> None:
    content = " ".join(
        [
            "<html><head><title>Privacy Policy | Example</title>",
            '<meta name="description" content="Privacy Policy explaining GDPR data handling for customers.">',
            '<link rel="canonical" href="https://example.com/privacy-policy">',
            "</head><body><main><h1>Privacy Policy</h1>",
            "<p>This privacy policy explains GDPR, consent, account data, and customer rights.</p>",
            "</main></body></html>",
        ]
    )

    signal = _classify_browser_extract_quality(
        {
            "extractor": "html",
            "extraction_score": 1200.0,
            "title": "Privacy Policy | Example",
            "description": "Privacy Policy explaining GDPR data handling for customers.",
        },
        content,
        requested_url="https://example.com/legal",
        final_url="https://example.com/privacy-policy",
    )

    assert signal is None


@pytest.mark.asyncio
async def test_browser_fetch_returns_html_passthrough() -> None:
    manager = _FakeManager(html="<html><body>raw</body></html>")
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]
    result = await backend.fetch("https://example.com", output_format="html")
    assert "<html>" in result.output


@pytest.mark.asyncio
async def test_browser_fetch_recovers_consent_redirect_and_renavigates() -> None:
    manager = _ConsentRedirectManager()
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]

    result = await backend.fetch(
        "https://maso-zeleninove-prikrmy.heureka.cz/hipp-bio-snackie/",
        output_format="markdown",
    )

    assert not result.is_error
    assert "HiPP BIO Snackie" in result.output
    assert manager.session is not None
    assert manager.session.page.evaluate_calls >= 1
    assert manager.session.page.goto_calls[0]["url"] == (
        "https://maso-zeleninove-prikrmy.heureka.cz/hipp-bio-snackie/"
    )
    extracted = (result.metadata or {}).get("extracted_document") or {}
    assert extracted.get("browser_consent_redirect_recovered") is True


@pytest.mark.asyncio
async def test_browser_fetch_waits_for_rendered_body_before_extracting() -> None:
    manager = _FakeManager(html="<html><head><title>Shell</title></head><body></body></html>")
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]

    result = await backend.fetch("https://example.com", output_format="html")

    assert not result.is_error
    assert manager.closed == [manager.opened[0]["session_id"]]


@pytest.mark.asyncio
async def test_browser_fetch_returns_provider_error_page_as_error() -> None:
    manager = _FakeManager(
        html=(
            "<html><head><title>Error Page | eBay</title></head><body>"
            "<h1>SORRY</h1><p>Something went wrong on our end.</p>"
            "<p>Please go back and try again.</p></body></html>"
        )
    )
    backend = BrowserFetchBackend(manager, headed=True)  # type: ignore[arg-type]

    result = await backend.fetch("https://www.ebay.com/itm/257616988765")

    assert result.is_error
    assert (result.metadata or {}).get("browser_block_signal") == "provider_error_page"


@pytest.mark.asyncio
async def test_browser_fetch_rejects_http_error_after_consent_recovery() -> None:
    manager = _ConsentRedirectManager(goto_status=403)
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]

    result = await backend.fetch(
        "https://maso-zeleninove-prikrmy.heureka.cz/hipp-bio-snackie/",
        output_format="markdown",
    )

    assert result.is_error
    assert "HTTP 403" in result.output
    assert (result.metadata or {}).get("browser_block_signal") == "http_status_403"


@pytest.mark.asyncio
async def test_browser_fetch_propagates_pool_timeout_as_error() -> None:
    manager = _FakeManager(raise_on_open=TimeoutError("no slot"))
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]
    result = await backend.fetch("https://example.com")
    assert result.is_error
    assert "session slot" in result.output
    assert (result.metadata or {}).get("browser_pool_timeout") is True
    assert manager.closed == []


@pytest.mark.asyncio
async def test_browser_fetch_rejects_http_error_document_with_extractable_html() -> None:
    manager = _FakeManager(
        html="<html><body><h1>Error Page</h1><p>Something went wrong.</p></body></html>",
        navigation_status=403,
    )
    backend = BrowserFetchBackend(manager, headed=True)  # type: ignore[arg-type]

    result = await backend.fetch("https://www.ebay.com/itm/257616988765")

    assert result.is_error
    assert "HTTP 403" in result.output
    assert (result.metadata or {}).get("browser_fetch_mode") == "headed"
    assert (result.metadata or {}).get("browser_block_signal") == "http_status_403"
    assert manager.closed == [manager.opened[0]["session_id"]]


@pytest.mark.asyncio
async def test_browser_fetch_handles_runtime_unavailable() -> None:
    manager = _FakeManager(raise_on_open=RuntimeError("Browser runtime disabled"))
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]
    result = await backend.fetch("https://example.com")
    assert result.is_error
    assert "Browser runtime unavailable" in result.output


@pytest.mark.asyncio
async def test_browser_fetch_rejects_invalid_url() -> None:
    manager = _FakeManager()
    backend = BrowserFetchBackend(manager)  # type: ignore[arg-type]
    result = await backend.fetch("ftp://example.com/file")
    assert result.is_error
    assert "Unsupported URL" in result.output
    assert manager.opened == []


# ---------------------------------------------------------------------------
# get_browser_fetch_backend wiring
# ---------------------------------------------------------------------------


def test_get_browser_fetch_backend_respects_disabled_manager() -> None:
    metadata = {BROWSER_MANAGER_KEY: BrowserManager(enabled=False)}
    assert get_browser_fetch_backend(metadata) is None


def test_get_browser_fetch_backend_caches_per_manager() -> None:
    manager = BrowserManager(enabled=True)
    metadata = {BROWSER_MANAGER_KEY: manager}
    a = get_browser_fetch_backend(metadata)
    b = get_browser_fetch_backend(metadata)
    assert a is b
    # New manager triggers a new backend instance.
    new_manager = BrowserManager(enabled=True)
    metadata[BROWSER_MANAGER_KEY] = new_manager
    c = get_browser_fetch_backend(metadata)
    assert c is not a


def test_preferred_browser_fetch_uses_headed_when_available() -> None:
    manager = BrowserManager(enabled=True, headed_allowed=True)
    metadata = {BROWSER_MANAGER_KEY: manager}

    backend = get_preferred_browser_fetch_backend(metadata)

    assert backend is get_headed_browser_fetch_backend(metadata)
    assert backend is not None
    assert backend.headed is True


def test_resolve_browser_fetch_prefers_headed_when_available() -> None:
    manager = BrowserManager(enabled=True, headed_allowed=True)
    metadata = {BROWSER_MANAGER_KEY: manager}

    backend = resolve_fetch_backend(metadata, "browser")

    assert isinstance(backend, BrowserFetchBackend)
    assert backend.headed is True


@pytest.mark.asyncio
async def test_headed_browser_fetch_uses_native_browser_identity() -> None:
    manager = _FakeManager()
    backend = BrowserFetchBackend(manager, headed=True)  # type: ignore[arg-type]

    result = await backend.fetch("https://example.com")

    assert not result.is_error
    assert manager.opened[0]["browser_settings"] == {"auto_consent": "off"}
    extracted = (result.metadata or {}).get("extracted_document") or {}
    assert extracted.get("browser_fetch_mode") == "headed"


def test_browser_navigation_error_never_exposes_internal_runtime_url() -> None:
    manager = _FakeManager()
    backend = BrowserFetchBackend(manager, headed=True)  # type: ignore[arg-type]
    session = SimpleNamespace(
        navigation_status=401,
        navigation_url="https://patchright-init-script-inject.internal/",
    )
    result = backend._navigation_http_error(  # noqa: SLF001
        session,
        requested_url="https://www.reuters.com/world/article",
    )
    assert result is not None and result.is_error
    assert "patchright-init-script-inject.internal" not in result.output
    assert "https://www.reuters.com/world/article" in result.output
    assert result.metadata["browser_failure_category"] == "browser_navigation_failed"


# ---------------------------------------------------------------------------
# BrowserManager wait_for_slot semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wait_for_slot_false_raises_immediately_when_full() -> None:
    manager = BrowserManager(max_sessions=1)
    manager._open_in_flight = 1  # noqa: SLF001 — simulate one outstanding open
    with pytest.raises(RuntimeError, match="session limit"):
        await manager._reserve_open_slot(  # noqa: SLF001
            headless=True,
            wait_for_slot=False,
            wait_timeout_seconds=0,
        )


@pytest.mark.asyncio
async def test_wait_for_slot_true_blocks_until_slot_available() -> None:
    manager = BrowserManager(max_sessions=1)
    manager._open_in_flight = 1  # noqa: SLF001
    queue_started = asyncio.Event()
    queue_finished = asyncio.Event()

    async def waiter() -> None:
        queue_started.set()
        await manager._reserve_open_slot(  # noqa: SLF001
            headless=True,
            wait_for_slot=True,
            wait_timeout_seconds=2.0,
        )
        queue_finished.set()

    task = asyncio.create_task(waiter())
    await queue_started.wait()
    # The waiter should still be blocked.
    await asyncio.sleep(0.05)
    assert not queue_finished.is_set()

    # Free the simulated slot; the waiter should pick it up shortly.
    manager._open_in_flight = 0  # noqa: SLF001
    await asyncio.wait_for(queue_finished.wait(), timeout=1.0)
    await task


@pytest.mark.asyncio
async def test_wait_for_slot_times_out_when_pool_stays_full() -> None:
    manager = BrowserManager(max_sessions=1)
    manager._open_in_flight = 1  # noqa: SLF001
    with pytest.raises(TimeoutError):
        await manager._reserve_open_slot(  # noqa: SLF001
            headless=True,
            wait_for_slot=True,
            wait_timeout_seconds=0.1,
        )


# ---------------------------------------------------------------------------
# Auto-fallback in handle_web_fetch
# ---------------------------------------------------------------------------


class _FakeContext:
    def __init__(
        self,
        runtime_metadata: dict[str, Any],
        shared_runtime_metadata: dict[str, Any] | None = None,
    ) -> None:
        self.runtime_metadata = runtime_metadata
        self.shared_runtime_metadata = shared_runtime_metadata or {}


def test_web_fetch_identity_uses_authenticated_runtime_access_across_scopes() -> None:
    from cognis.tools.executor.web.handlers import _web_fetch_user_identity

    first = _FakeContext(
        {"runtime_access": {"user_email": "User@Example.com"}},
    )
    first.execution_scope_id = "scope-one"
    second = _FakeContext(
        {"runtime_access": {"user_email": "User@Example.com"}},
    )
    second.execution_scope_id = "scope-two"
    other = _FakeContext(
        {"runtime_access": {"user_email": "other@example.com"}},
    )
    other.execution_scope_id = "scope-one"

    assert _web_fetch_user_identity(first) == "user@example.com"
    assert _web_fetch_user_identity(second) == "user@example.com"
    assert _web_fetch_user_identity(other) == "other@example.com"


@pytest.mark.asyncio
async def test_handle_web_fetch_auto_fallback_uses_browser_on_cloudflare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    primary_calls: list[str] = []
    browser_calls: list[str] = []

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            primary_calls.append(url)
            return ToolResult(
                output="This site is protected by Cloudflare and requires browser access.",
                is_error=True,
                metadata={"cloudflare_blocked": True},
            )

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            browser_calls.append(url)
            return ToolResult(output="rendered content")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )

    metadata: dict[str, Any] = {
        "web_fetch_backend": "direct",
        "web_fetch_fallback_browser": True,
    }
    ctx = _FakeContext(metadata)
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)

    assert primary_calls == ["https://example.com"]
    assert browser_calls == ["https://example.com"]
    assert not result.is_error
    assert "rendered content" in result.output
    assert "[[page:1]]" in result.output
    assert (result.metadata or {}).get("browser_fallback") is True
    assert (result.metadata or {}).get("stored_output")
    assert (result.metadata or {}).get("output_anchors")


@pytest.mark.asyncio
async def test_handle_web_fetch_auto_fallback_uses_browser_on_blank_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers
    from cognis.tools.executor.web.headers import format_response_result

    browser_calls: list[str] = []

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            response = httpx.Response(
                200,
                content=b"",
                request=httpx.Request("GET", url),
            )
            return format_response_result(response, "markdown")

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            browser_calls.append(url)
            return ToolResult(output="rendered content")

    monkeypatch.setattr(handlers, "resolve_fetch_backend", lambda *_args, **_kwargs: _FakePrimary())
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda _metadata: _FakeBrowser(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
        }
    )
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)

    assert browser_calls == ["https://example.com"]
    assert not result.is_error
    assert "rendered content" in result.output
    assert (result.metadata or {}).get("browser_fallback") is True


@pytest.mark.asyncio
async def test_handle_web_fetch_explicit_direct_still_allows_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="This site is protected by Cloudflare.",
                is_error=True,
                metadata={"cloudflare_blocked": True},
            )

    browser_used = False

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            nonlocal browser_used
            browser_used = True
            return ToolResult(output="rendered content")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
        }
    )
    result = await handlers.handle_web_fetch(
        {"url": "https://example.com", "backend": "direct"}, ctx
    )
    assert not result.is_error
    assert browser_used is True


@pytest.mark.asyncio
async def test_handle_web_fetch_empty_verification_page_attempts_browser_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="",
                metadata={
                    "extracted_document": {
                        "extractor": "empty",
                        "extraction_score": 0.0,
                        "title": "Reddit - Please wait for verification",
                    }
                },
            )

    browser_used = False

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            nonlocal browser_used
            browser_used = True
            return ToolResult(output="rendered content")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
        }
    )
    result = await handlers.handle_web_fetch(
        {"url": "https://www.reddit.com/r/quails/comments/t8r4dd/example/"}, ctx
    )

    assert not result.is_error
    assert browser_used is True
    assert "rendered content" in result.output


@pytest.mark.asyncio
async def test_handle_web_fetch_reads_old_reddit_through_www_reddit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Logged-out old.reddit.com always redirects to its login page."""
    from cognis.tools.executor.web import handlers

    fetched_urls: list[str] = []

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            fetched_urls.append(url)
            return ToolResult(output="HTTP 403: Blocked", is_error=True)

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            fetched_urls.append(url)
            return ToolResult(output="PuraMax owner thread")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(handlers, "get_browser_fetch_backend", lambda metadata: _FakeBrowser())

    ctx = _FakeContext({"web_fetch_backend": "direct", "web_fetch_fallback_browser": True})
    result = await handlers.handle_web_fetch(
        {"url": "old.reddit.com/r/petkit/search/?q=PuraMax&restrict_sr=on"}, ctx
    )

    expected = "https://www.reddit.com/r/petkit/search/?q=PuraMax&restrict_sr=on"
    assert fetched_urls == [expected, expected]
    assert not result.is_error
    assert "PuraMax owner thread" in result.output
    metadata = result.metadata or {}
    assert (
        metadata.get("requested_url") == "old.reddit.com/r/petkit/search/?q=PuraMax&restrict_sr=on"
    )
    assert metadata.get("url_rewritten_to") == expected


@pytest.mark.asyncio
async def test_handle_web_fetch_preserves_partial_primary_when_browser_fallback_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Useful primary content that remains incomplete.",
                metadata={
                    "primary_backend": "direct",
                    "extracted_document": {
                        "semantic_quality": {"status": "partial", "score": 45.0}
                    },
                },
            )

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Access denied",
                is_error=True,
                metadata={"browser_blocked": True},
            )

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )

    result = await handlers.handle_web_fetch(
        {"url": "https://example.com/article"},
        _FakeContext(
            {
                "web_fetch_backend": "direct",
                "web_fetch_fallback_browser": True,
            }
        ),
    )

    assert not result.is_error
    assert "Useful primary content" in result.output
    metadata = result.metadata or {}
    assert metadata["browser_fallback_selection"] == "primary_preserved"
    assert metadata["browser_fallback_success"] is False


@pytest.mark.asyncio
async def test_handle_web_fetch_reserves_deadline_for_browser_after_primary_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _SlowPrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            await asyncio.sleep(5)
            return ToolResult(output="late primary")

    class _FastBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Rendered article body with enough substantive words to be useful.",
                metadata={
                    "extracted_document": {
                        "semantic_quality": {"status": "complete", "score": 80.0}
                    }
                },
            )

    monkeypatch.setattr(handlers, "resolve_fetch_backend", lambda *_args, **_kwargs: _SlowPrimary())
    monkeypatch.setattr(
        handlers,
        "get_headed_browser_fetch_backend",
        lambda _metadata: _FastBrowser(),
    )
    result = await handlers.handle_web_fetch(
        {"url": "https://example.com/article", "timeout": 2},
        _FakeContext(
            {
                "web_fetch_backend": "direct",
                "web_fetch_fallback_browser": True,
                "web_browser_fetch_headed_fallback_enabled": True,
            }
        ),
    )
    assert not result.is_error
    assert "Rendered article body" in result.output
    assert (result.metadata or {})["browser_fallback_mode"] == "headed"


@pytest.mark.asyncio
async def test_handle_web_fetch_disabled_fallback_returns_primary_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="HTTP 503: Service Unavailable",
                is_error=True,
            )

    browser_used = False

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            nonlocal browser_used
            browser_used = True
            return ToolResult(output="rendered content")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": False,
        }
    )
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)
    assert result.is_error
    assert browser_used is False
    assert "Browser fallback is disabled" in result.output
    metadata = result.metadata or {}
    assert metadata.get("browser_fallback_attempted") is False
    assert metadata.get("browser_fallback_skipped_reason") == "fallback_disabled"


@pytest.mark.asyncio
async def test_handle_web_fetch_no_fallback_for_4xx_user_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            # Plain missing pages are not browser-fixable, so 404 should not retry.
            return ToolResult(output="HTTP 404: Not Found", is_error=True)

    browser_used = False

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            nonlocal browser_used
            browser_used = True
            return ToolResult(output="rendered content")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )

    ctx = _FakeContext({"web_fetch_backend": "direct"})
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)
    assert result.is_error
    assert "404" in result.output
    assert browser_used is False


@pytest.mark.asyncio
async def test_handle_web_fetch_retries_401_through_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(output="HTTP 401: Unauthorized", is_error=True)

    browser_used = False

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            nonlocal browser_used
            browser_used = True
            return ToolResult(output="rendered content")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
        }
    )
    result = await handlers.handle_web_fetch(
        {"url": "https://example.com", "backend": "direct"}, ctx
    )
    assert not result.is_error
    assert browser_used is True


@pytest.mark.asyncio
async def test_handle_web_fetch_retries_provider_error_page_through_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Web fetch loaded a provider-generated error page.",
                is_error=True,
                metadata={
                    "direct_fetch_blocked": True,
                    "direct_fetch_block_signal": "provider_error_page",
                },
            )

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(output="rendered listing")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
            "web_browser_fetch_headed_fallback_enabled": False,
        }
    )
    result = await handlers.handle_web_fetch({"url": "https://www.ebay.com/itm/1"}, ctx)

    assert not result.is_error
    assert "rendered listing" in result.output


@pytest.mark.asyncio
async def test_handle_web_fetch_skips_browser_for_terminal_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Could not resolve host dead.example; DNS returned no usable address.",
                is_error=True,
                metadata={
                    "failure_category": "dns_resolution_failed",
                    "browser_fallback_recommended": False,
                },
            )

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            raise AssertionError("terminal DNS failure must not launch browser")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeBrowser(),
    )
    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
        }
    )

    result = await handlers.handle_web_fetch({"url": "https://dead.example/"}, ctx)

    assert result.is_error
    assert "Could not resolve host" in result.output
    assert (result.metadata or {}).get("browser_fallback_recommended") is False


@pytest.mark.asyncio
async def test_fetch_ignores_stale_backend_override_and_uses_configured_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    metadata: dict[str, Any] = {"web_fetch_backend": "direct"}

    class _FakeDirect:
        async def fetch(self, *_args: object, **_kwargs: object) -> ToolResult:
            return ToolResult(output="configured direct")

    resolver = MagicMock(return_value=_FakeDirect())
    monkeypatch.setattr(handlers, "resolve_fetch_backend", resolver)

    ctx = _FakeContext(metadata)
    result = await handlers.handle_web_fetch(
        {"url": "https://example.com", "backend": "browser"}, ctx
    )
    assert not result.is_error
    assert "configured direct" in result.output
    resolver.assert_called_once_with(metadata)


@pytest.mark.asyncio
async def test_handle_web_fetch_escalates_to_headed_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Direct HTTP fetch was blocked by Cloudflare",
                is_error=True,
                metadata={"cloudflare_blocked": True},
            )

    class _FakeHeadless:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            raise AssertionError("headless fallback should not run when headed is available")

    headed_called = False

    class _FakeHeaded:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            nonlocal headed_called
            headed_called = True
            return ToolResult(output="rendered headed content")

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeHeadless(),
    )
    monkeypatch.setattr(
        handlers,
        "get_headed_browser_fetch_backend",
        lambda metadata: _FakeHeaded(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
            "web_browser_fetch_headed_fallback_enabled": True,
        }
    )
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)

    assert not result.is_error
    assert headed_called is True
    metadata = result.metadata or {}
    assert metadata.get("browser_fallback") is True
    assert metadata.get("browser_fallback_mode") == "headed"
    assert metadata.get("browser_fallback_modes_attempted") == ["headed"]
    assert metadata.get("primary_backend") == "direct"


@pytest.mark.asyncio
async def test_handle_web_fetch_combined_diagnostic_when_all_fallbacks_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Direct HTTP fetch was blocked by Cloudflare",
                is_error=True,
                metadata={"cloudflare_blocked": True, "direct_fetch_blocked": True},
            )

    class _FakeHeadless:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            raise AssertionError("headless fallback should not run when headed is available")

    class _FakeHeaded:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(output="headed still blocked", is_error=True)

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeHeadless(),
    )
    monkeypatch.setattr(
        handlers,
        "get_headed_browser_fetch_backend",
        lambda metadata: _FakeHeaded(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
            "web_browser_fetch_headed_fallback_enabled": True,
        }
    )
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)

    assert result.is_error
    assert "direct fetch failed" in result.output.lower()
    assert "headed browser fallback failed" in result.output.lower()
    metadata = result.metadata or {}
    assert metadata.get("browser_fallback_attempted") is True
    assert metadata.get("browser_fallback_modes_attempted") == ["headed"]
    assert metadata.get("browser_fallback_success") is False
    assert metadata.get("cloudflare_blocked") is True


@pytest.mark.asyncio
async def test_headed_fallback_unavailable_uses_headless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Direct HTTP fetch was blocked by Cloudflare",
                is_error=True,
                metadata={"cloudflare_blocked": True},
            )

    class _FakeHeadless:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(output="headless blocked", is_error=True)

    headed_called = False

    class _FakeHeaded:
        async def fetch(self, url: str, **_: Any) -> ToolResult:  # pragma: no cover - guard
            nonlocal headed_called
            headed_called = True
            return ToolResult(output="should not run", is_error=False)

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeHeadless(),
    )
    monkeypatch.setattr(
        handlers,
        "get_headed_browser_fetch_backend",
        lambda metadata: None,
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
            "web_browser_fetch_headed_fallback_enabled": False,
        }
    )
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)

    assert result.is_error
    assert headed_called is False
    assert "headed browser fallback is disabled" in result.output.lower()
    metadata = result.metadata or {}
    assert metadata.get("browser_fallback_modes_attempted") == ["headless"]
    assert "headed_fallback_skipped_reason" in metadata


@pytest.mark.asyncio
async def test_handle_web_fetch_treats_headed_empty_extraction_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Direct HTTP fetch was blocked by Cloudflare",
                is_error=True,
                metadata={"cloudflare_blocked": True},
            )

    class _FakeHeadless:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            raise AssertionError("headless fallback should not run when headed is available")

    class _FakeHeaded:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="",
                metadata={
                    "extracted_document": {
                        "browser_block_signal": "empty_extraction",
                        "extraction_status": "blocked_or_empty:empty_extraction",
                    }
                },
            )

    monkeypatch.setattr(
        handlers,
        "resolve_fetch_backend",
        lambda *args, **kwargs: _FakePrimary(),  # noqa: ARG005
    )
    monkeypatch.setattr(
        handlers,
        "get_browser_fetch_backend",
        lambda metadata: _FakeHeadless(),
    )
    monkeypatch.setattr(
        handlers,
        "get_headed_browser_fetch_backend",
        lambda metadata: _FakeHeaded(),
    )

    ctx = _FakeContext(
        {
            "web_fetch_backend": "direct",
            "web_fetch_fallback_browser": True,
            "web_browser_fetch_headed_fallback_enabled": True,
        }
    )
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)

    assert result.is_error
    assert "headed browser fallback failed" in result.output.lower()
    assert "empty_extraction" in result.output
    metadata = result.metadata or {}
    assert metadata.get("browser_fallback_modes_attempted") == ["headed"]
    assert metadata.get("browser_fallback_success") is False


@pytest.mark.asyncio
async def test_headed_fallback_skipped_when_manager_does_not_allow_headed() -> None:
    from cognis.tools.executor.web.backends import (
        get_headed_browser_fetch_backend,
        headed_fallback_enabled,
    )

    manager = BrowserManager(enabled=True, headed_allowed=False)
    metadata: dict[str, Any] = {
        BROWSER_MANAGER_KEY: manager,
        "web_browser_fetch_headed_fallback_enabled": True,
    }
    assert headed_fallback_enabled(metadata) is False
    assert get_headed_browser_fetch_backend(metadata) is None


@pytest.mark.asyncio
async def test_browser_fetch_headed_mode_opens_headless_false() -> None:
    manager = _FakeManager(html="<html><body><h1>Hello</h1></body></html>")
    backend = BrowserFetchBackend(manager, headed=True)  # type: ignore[arg-type]

    result = await backend.fetch("https://example.com", output_format="markdown")

    assert not result.is_error
    assert backend.mode == "headed"
    assert backend.headed is True
    assert manager.opened, "expected open_session to be called"
    call = manager.opened[0]
    assert call["headless"] is False
    metadata = result.metadata or {}
    assert metadata.get("browser_fetch_mode") == "headed"
    assert metadata.get("browser_fetch") is True


@pytest.mark.asyncio
async def test_web_fetch_fallback_uses_manager_from_shared_runtime_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BrowserManager wired in shared_runtime_metadata is found by web_fetch."""
    from cognis.tools.executor.browser.manager import BROWSER_MANAGER_KEY
    from cognis.tools.executor.web import handlers

    class _FakePrimary:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            return ToolResult(
                output="Direct HTTP fetch was blocked by Cloudflare",
                is_error=True,
                metadata={"cloudflare_blocked": True},
            )

    browser_used = False

    class _FakeBrowser:
        async def fetch(self, url: str, **_: Any) -> ToolResult:
            nonlocal browser_used
            browser_used = True
            return ToolResult(output="rendered from browser")

    monkeypatch.setattr(handlers, "resolve_fetch_backend", lambda *a, **k: _FakePrimary())
    monkeypatch.setattr(handlers, "get_browser_fetch_backend", lambda metadata: _FakeBrowser())

    manager = BrowserManager(enabled=True)
    shared = {
        BROWSER_MANAGER_KEY: manager,
        "web_fetch_fallback_browser": True,
    }
    per_call = {
        "web_fetch_backend": "direct",
        "web_fetch_fallback_browser": True,
    }

    ctx = _FakeContext(per_call, shared_runtime_metadata=shared)
    result = await handlers.handle_web_fetch({"url": "https://example.com"}, ctx)

    assert not result.is_error
    assert browser_used is True
