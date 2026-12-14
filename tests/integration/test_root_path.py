"""Unit, integration, and server tests for ASGI ``root_path`` support."""

import base64
import hashlib
from pathlib import Path
from typing import Protocol, override

import httpx
import pytest

from lettia import App, Context, GuardSpec, Ok, RequestHead, op, public
from lettia.core import App as CoreApp
from lettia.core import Context as CoreContext
from lettia.core import Response, WebSocket
from lettia.core.request import RequestHead as CoreRequestHead
from lettia.extensions.docs import Provider, mount_docs, pages
from lettia.testing import TestClient, make_context
from tests.integration.server_harness import serve

PROVIDERS: list[Provider] = ["scalar", "swagger", "redoc"]


def _sri(data: bytes) -> str:
    return "sha384-" + base64.b64encode(hashlib.sha384(data).digest()).decode()


def _offline_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> Path:
    patched: dict[Provider, tuple[pages.Asset, ...]] = dict(pages.PROVIDER_ASSETS)
    new_assets: list[pages.Asset] = []
    for asset in pages.PROVIDER_ASSETS[provider]:
        content = f"/* {asset.name} */".encode()
        (tmp_path / asset.name).write_bytes(content)
        new_assets.append(pages.Asset(asset.name, asset.url, _sri(content)))
    patched[provider] = tuple(new_assets)
    monkeypatch.setattr(pages, "PROVIDER_ASSETS", patched)
    return tmp_path


# Importable app used by the real uvicorn --root-path server test below.
class _PingApi(Protocol):
    @op.get("/ping", guard=public)
    async def ping(self, c: Context[None], req: None) -> Ok[str]: ...


class _PingService(_PingApi):
    @override
    async def ping(self, c: Context[None], req: None) -> Ok[str]:
        return Ok(c.request.root_path)


root_path_docs_app = App(title="Subpath API", docs_url="/docs", docs_ui="scalar")
root_path_docs_app.mount(_PingService())


def test_request_head_and_make_context_normalize_root_path() -> None:
    assert CoreRequestHead(method="GET", path="/").root_path == ""
    assert CoreRequestHead(method="GET", path="/", root_path="/").root_path == ""
    assert (
        CoreRequestHead(method="GET", path="/", root_path="/api/").root_path == "/api"
    )
    assert CoreRequestHead(method="GET", path="/", root_path="api").root_path == "/api"

    ctx = make_context(path="/users", root_path="/api/", headers={"host": "ex.test"})
    assert ctx.request.root_path == "/api"
    assert ctx.request.path == "/users"
    assert ctx.request.base_url == "http://ex.test/"
    assert ctx.request.url == "http://ex.test/users"


async def test_core_routing_handles_prefixed_and_unprefixed_root_path() -> None:
    app = CoreApp()

    async def info(c: CoreContext) -> Response:
        return c.json(200, {"root_path": c.request.root_path, "path": c.request.path})

    app.get("/info", info)

    # Hypercorn / httpx style: root_path="/api", path="/info"
    async with TestClient(app, root_path="/api") as client:
        res = await client.get("/info")
        assert res.status_code == 200
        assert res.json() == {"root_path": "/api", "path": "/info"}

    # Uvicorn style: root_path="/api", path="/api/info"
    async with TestClient(app, root_path="/api") as client:
        res = await client.get("/api/info")
        assert res.status_code == 200
        assert res.json() == {"root_path": "/api", "path": "/api/info"}


async def test_websocket_and_guard_expose_root_path() -> None:
    seen_guard_root: list[str] = []
    check_root = GuardSpec[str]("check_root")

    async def read_root(head: RequestHead) -> str:
        seen_guard_root.append(head.root_path)
        return head.root_path

    class WsApi(Protocol):
        @op.websocket("/ws", guard=check_root)
        async def ws(self, c: Context[str], ws: WebSocket) -> None: ...

    class WsService(WsApi):
        @override
        async def ws(self, c: Context[str], ws: WebSocket) -> None:
            await ws.accept()
            await ws.send_text(f"{c.principal}|{ws.root_path}")
            await ws.close()

    app = App(guards=[check_root.use(read_root)])
    app.mount(WsService())

    async with TestClient(app, root_path="/api") as client:
        async with client.websocket_connect("/ws") as ws:
            assert ws.accepted
            assert await ws.receive_text() == "/api|/api"

    assert seen_guard_root == ["/api"]


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_docs_cdn_mode_resolves_openapi_and_same_origin_favicon_under_root_path(
    provider: Provider,
) -> None:
    app = App(title="Shop")
    mount_docs(app, "/docs", provider, favicon="/static/icon.svg")

    async with TestClient(app, root_path="/api") as client:
        res = await client.get("/docs")

    assert res.status_code == 200
    assert "/api/openapi.json" in res.text
    assert 'href="/api/static/icon.svg"' in res.text


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_docs_cdn_mode_keeps_external_favicon_unchanged_under_root_path(
    provider: Provider,
) -> None:
    app = App(title="Shop")
    mount_docs(app, "/docs", provider, favicon="https://cdn.example.com/icon.png")

    async with TestClient(app, root_path="/api") as client:
        res = await client.get("/docs")

    assert res.status_code == 200
    assert "/api/openapi.json" in res.text
    assert 'href="https://cdn.example.com/icon.png"' in res.text


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_docs_offline_mode_resolves_assets_and_openapi_under_root_path(
    provider: Provider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assets_dir = _offline_assets(tmp_path, monkeypatch, provider)
    app = App(title="Shop")
    mount_docs(
        app,
        "/docs",
        provider,
        favicon="/favicon.ico",
        assets=assets_dir,
    )

    async with TestClient(app, root_path="/api") as client:
        res = await client.get("/docs")
        assert res.status_code == 200
        assert "/api/openapi.json" in res.text
        assert 'href="/api/favicon.ico"' in res.text
        for asset in pages.PROVIDER_ASSETS[provider]:
            assert f"/api/docs/assets/{asset.name}" in res.text
            asset_res = await client.get(f"/docs/assets/{asset.name}")
            assert asset_res.status_code == 200


async def test_docs_under_mount_asgi_resolves_subpath_automatically() -> None:
    sub = App(title="Mounted API", docs_url="/docs", docs_ui="swagger")
    sub.mount(_PingService())

    parent = CoreApp()
    parent.mount_asgi("/api", sub)

    async with TestClient(parent) as client:
        docs_res = await client.get("/api/docs")
        openapi_res = await client.get("/api/openapi.json")
        ping_res = await client.get("/api/ping")

    assert docs_res.status_code == 200
    assert "/api/openapi.json" in docs_res.text
    assert openapi_res.status_code == 200
    assert ping_res.json() == "/api"


@pytest.mark.server
def test_uvicorn_with_root_path_serves_docs_and_openapi_under_subpath() -> None:
    target = "tests.integration.test_root_path:root_path_docs_app"
    with serve("uvicorn", target, "/ping", extra_args=["--root-path", "/api"]) as url:
        with httpx.Client(base_url=url, timeout=10, trust_env=False) as http:
            ping = http.get("/ping")
            docs = http.get("/docs")
            openapi = http.get("/openapi.json")

            assert ping.status_code == 200
            assert ping.json() == "/api"
            assert docs.status_code == 200
            assert "/api/openapi.json" in docs.text
            assert openapi.status_code == 200
            assert openapi.json()["info"]["title"] == "Subpath API"
