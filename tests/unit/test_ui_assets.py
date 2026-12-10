from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from cognis.api.compression import BufferedGZipMiddleware
from cognis.ui_assets import SPAMiddleware


async def _unused_app(
    scope, receive, send
) -> None:  # pragma: no cover - not called by these unit tests
    raise AssertionError("app should not be called")


def _middleware(directory: Path) -> SPAMiddleware:
    return SPAMiddleware(_unused_app, directory=directory)


def test_spa_static_service_worker_is_not_http_cached(tmp_path: Path) -> None:
    (tmp_path / "service-worker.js").write_text("self.skipWaiting();", encoding="utf-8")

    response = _middleware(tmp_path)._resolve_file("/service-worker.js")

    assert response is not None
    assert response.headers["cache-control"] == "no-cache"


def test_spa_static_html_shell_is_not_http_cached(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<!doctype html>", encoding="utf-8")

    response = _middleware(tmp_path)._resolve_file("/")

    assert response is not None
    assert response.headers["cache-control"] == "no-cache"


def test_spa_static_immutable_assets_use_long_cache(tmp_path: Path) -> None:
    asset = tmp_path / "_app" / "immutable" / "entry" / "app.abc123.js"
    asset.parent.mkdir(parents=True)
    asset.write_text("console.log('ok');", encoding="utf-8")

    response = _middleware(tmp_path)._resolve_file("/_app/immutable/entry/app.abc123.js")

    assert response is not None
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_bundled_ui_does_not_shadow_inference_routes(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html>UI shell</html>")
    app = FastAPI()

    @app.get("/v1/models")
    def models():
        return {"object": "list", "data": []}

    app.add_middleware(SPAMiddleware, directory=tmp_path)
    with TestClient(app) as client:
        assert client.get("/v1/models").json() == {"object": "list", "data": []}
        assert client.get("/v1/missing").status_code == 404
        assert "UI shell" in client.get("/settings").text


def test_public_links_open_on_the_server_unless_a_signed_in_browser_asks(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html>UI shell</html>")
    app = FastAPI()

    @app.get("/s/{token}")
    def signed(token: str):
        return {"signed": token}

    app.add_middleware(SPAMiddleware, directory=tmp_path)
    signed_token = "ZGx2X2FiYy4xLmRlZg"
    browser = {"accept": "text/html,application/xhtml+xml"}
    with TestClient(app) as client:
        # A comment link always opens the public reader in the app.
        comment = client.get("/s/" + "a1" * 11)
        assert "UI shell" in comment.text
        assert comment.headers["referrer-policy"] == "no-referrer"
        # A signed link opens on the server for guests and for non-browser clients.
        assert client.get(f"/s/{signed_token}", headers=browser).json() == {"signed": signed_token}
        client.cookies.set("cognis_session", "session")
        assert client.get(f"/s/{signed_token}").json() == {"signed": signed_token}
        # A signed-in browser gets the app, which may open the reader's own view.
        assert "UI shell" in client.get(f"/s/{signed_token}", headers=browser).text
        assert client.get(f"/s/{signed_token}?public=1", headers=browser).json() == {
            "signed": signed_token
        }


def test_spa_serves_brotli_sidecar_and_gzip_without_a_gzip_copy(tmp_path: Path) -> None:
    import gzip

    import brotli

    # Larger than one streaming chunk, so gzip spans several body messages.
    content = b"".join(f"console.log('cognis {i}');\n".encode() for i in range(8000))
    asset = tmp_path / "_app" / "immutable" / "chunks" / "app.abc123.js"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(content)
    asset.with_name(asset.name + ".br").write_bytes(brotli.compress(content))
    (tmp_path / "index.html").write_text("<html>UI shell</html>")
    # Same order as create_app: SPA outermost, buffered API gzip inside it.
    app = FastAPI()
    app.add_middleware(BufferedGZipMiddleware)
    app.add_middleware(SPAMiddleware, directory=tmp_path)
    url = "/_app/immutable/chunks/app.abc123.js"

    with TestClient(app) as client:
        br = client.get(url, headers={"Accept-Encoding": "gzip, deflate, br"})
        assert br.headers["content-encoding"] == "br"
        assert br.headers["vary"] == "Accept-Encoding"
        assert br.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert "javascript" in br.headers["content-type"]
        assert br.content == content

        # Plain-HTTP browsers do not offer br.
        with client.stream("GET", url, headers={"Accept-Encoding": "gzip, deflate"}) as gz:
            wire = b"".join(gz.iter_raw())
        assert gz.headers["content-encoding"] == "gzip"
        assert gz.headers["vary"] == "Accept-Encoding"
        assert gz.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert "javascript" in gz.headers["content-type"]
        # One gzip layer: a second one would decompress to gzip bytes.
        assert gzip.decompress(wire) == content
        assert len(wire) < len(content) // 4

        identity = client.get(url, headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in identity.headers
        assert identity.headers["content-length"] == str(len(content))
        assert identity.content == content

        ranged = client.get(url, headers={"Accept-Encoding": "gzip, br", "Range": "bytes=0-9"})
        assert ranged.status_code == 206
        assert "content-encoding" not in ranged.headers
        assert ranged.content == content[:10]

        for accept in ("gzip, br", "gzip"):
            head = client.head(url, headers={"Accept-Encoding": accept})
            assert head.status_code == 200
            assert "content-encoding" not in head.headers
            assert head.headers["content-length"] == str(len(content))


def test_spa_does_not_shadow_files_ending_with_sidecar_suffix(tmp_path: Path) -> None:
    (tmp_path / "plain.txt").write_text("hello")
    response = _middleware(tmp_path)._resolve_file("/plain.txt", accept_encoding="br, gzip")
    assert response is not None
    assert "content-encoding" not in response.headers
    assert "vary" not in response.headers
