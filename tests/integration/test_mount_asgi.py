"""Integration tests for ``mount_asgi`` on ``App`` and ``Group``."""

from collections.abc import MutableMapping
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket as StarletteWebSocket

from lettia import App
from lettia.core import App as CoreApp
from lettia.core import Context, Receive, Response, Send, StartupError, WebSocket
from lettia.testing import TestClient


def _echo_asgi() -> Any:
    async def sub_app(
        scope: MutableMapping[str, Any], receive: Receive, send: Send
    ) -> None:
        if scope["type"] == "http":
            payload = (
                f"root={scope.get('root_path', '')}|"
                f"path={scope['path']}|"
                f"raw={scope.get('raw_path', b'').decode('latin-1')}"
            ).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send(
                {"type": "http.response.body", "body": payload, "more_body": False}
            )
        elif scope["type"] == "websocket":
            msg = await receive()
            assert msg["type"] == "websocket.connect"
            await send({"type": "websocket.accept"})
            await send(
                {
                    "type": "websocket.send",
                    "text": (
                        f"ws:root={scope.get('root_path', '')}|"
                        f"path={scope['path']}|"
                        f"raw={scope.get('raw_path', b'').decode('latin-1')}"
                    ),
                }
            )
            await send({"type": "websocket.close", "code": 1000, "reason": ""})

    return sub_app


async def test_mount_asgi_rewrites_root_path_path_and_raw_path_for_http_and_ws() -> (
    None
):
    app = CoreApp()
    app.mount_asgi("/sub", _echo_asgi())

    async with TestClient(app) as client:
        exact = await client.get("/sub")
        nested = await client.get("/sub/items/a%2Fb")
        other = await client.get("/sub2")

        assert exact.status_code == 200
        assert exact.text == "root=/sub|path=/|raw=/"
        assert nested.status_code == 200
        assert nested.text == "root=/sub|path=/items/a/b|raw=/items/a%2Fb"
        assert other.status_code == 404

        async with client.websocket_connect("/sub/chat") as ws:
            assert ws.accepted
            assert await ws.receive_text() == "ws:root=/sub|path=/chat|raw=/chat"


async def test_mount_asgi_works_on_nested_groups_and_preserves_parent_root_path() -> (
    None
):
    app = App()
    api = app.group("/v1").group("/ext")
    api.mount_asgi("/metrics", _echo_asgi())
    api.mount_asgi("/", _echo_asgi())

    async with TestClient(app, root_path="/proxy") as client:
        res_metrics = await client.get("/v1/ext/metrics/prom")
        res_group_root = await client.get("/v1/ext/other")

    assert res_metrics.status_code == 200
    assert res_metrics.text == "root=/proxy/v1/ext/metrics|path=/prom|raw=/prom"
    assert res_group_root.status_code == 200
    assert res_group_root.text == "root=/proxy/v1/ext|path=/other|raw=/other"


async def test_mount_asgi_precedence_and_root_fallback() -> None:
    app = CoreApp()

    async def static_override(c: Context) -> Response:
        return c.text(200, "lettia-static")

    async def wildcard_handler(c: Context) -> Response:
        return c.text(200, f"wildcard:{c.path_params['*']}")

    app.get("/sub/override", static_override)
    app.get("/files/*", wildcard_handler)
    app.mount_asgi("/sub", _echo_asgi())
    app.mount_asgi("/sub/deep", _echo_asgi())
    app.mount_asgi("/files/raw", _echo_asgi())
    app.mount_asgi("/", _echo_asgi())

    async with TestClient(app) as client:
        # Exact static route wins over mounted sub-app; wrong method on it is 405.
        assert (await client.get("/sub/override")).text == "lettia-static"
        assert (await client.post("/sub/override")).status_code == 405
        # Longest mount prefix wins over shorter mount prefix.
        assert (await client.get("/sub/deep/x")).text == (
            "root=/sub/deep|path=/x|raw=/x"
        )
        assert (await client.get("/sub/other")).text == (
            "root=/sub|path=/other|raw=/other"
        )
        # Mount wins over wildcard route on the same prefix; wildcard still serves rest.
        assert (await client.get("/files/raw/a")).text == (
            "root=/files/raw|path=/a|raw=/a"
        )
        # Root fallback catches paths not matched by specific Lettia routes.
        assert (await client.get("/fallback/here")).text == (
            "root=|path=/fallback/here|raw=/fallback/here"
        )


async def test_mount_asgi_wildcard_still_matches_when_no_mount_matches() -> None:
    app = CoreApp()

    async def spa(c: Context) -> Response:
        return c.text(200, f"spa:{c.path_params['*']}")

    app.get("/*", spa)
    app.mount_asgi("/api", _echo_asgi())

    async with TestClient(app) as client:
        assert (await client.get("/api/ping")).text == "root=/api|path=/ping|raw=/ping"
        assert (await client.get("/home/page")).text == "spa:home/page"


async def test_mount_asgi_hosts_real_starlette_sub_app_for_http_and_websocket() -> None:
    async def hello(request: StarletteRequest) -> JSONResponse:
        return JSONResponse(
            {
                "name": request.path_params["name"],
                "root_path": request.scope.get("root_path", ""),
            }
        )

    async def ws_echo(ws: StarletteWebSocket) -> None:
        await ws.accept()
        text = await ws.receive_text()
        await ws.send_text(f"starlette:{text}")
        await ws.close()

    starlette_app = Starlette(
        routes=[
            Route("/hello/{name}", hello),
            WebSocketRoute("/echo", ws_echo),
        ]
    )

    app = App()

    async def health(c: Context) -> Response:
        return c.text(200, "ok")

    async def lettia_ws(ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_text("lettia")
        await ws.close()

    app.get("/health", health)
    app.websocket("/legacy/local", lettia_ws)
    app.mount_asgi("/legacy", starlette_app)

    async with TestClient(app) as client:
        assert (await client.get("/health")).text == "ok"

        res = await client.get("/legacy/hello/ann")
        assert res.status_code == 200
        assert res.json() == {"name": "ann", "root_path": "/legacy"}

        async with client.websocket_connect("/legacy/local") as ws_local:
            assert ws_local.accepted
            assert await ws_local.receive_text() == "lettia"

        async with client.websocket_connect("/legacy/echo") as ws_sub:
            assert ws_sub.accepted
            await ws_sub.send_text("ping")
            assert await ws_sub.receive_text() == "starlette:ping"


def test_mount_asgi_validation_conflicts_and_post_build_errors() -> None:
    app = CoreApp()
    app.mount_asgi("/metrics", _echo_asgi())
    app.mount_asgi("/metrics", _echo_asgi())
    app.mount_asgi("/bad/", _echo_asgi())
    app.mount_asgi("no-slash", _echo_asgi())
    app.mount_asgi("/bad/{id}", _echo_asgi())
    app.group("/v1").mount_asgi("rel", _echo_asgi())

    with pytest.raises(StartupError) as caught:
        app.build()

    joined = "\n".join(caught.value.problems)
    assert "already registered" in joined
    assert "'/bad/'" in joined
    assert "'no-slash'" in joined
    assert "'/bad/{id}'" in joined
    assert "'rel'" in joined

    built = CoreApp()
    built.build()
    with pytest.raises(RuntimeError, match="already built"):
        built.mount_asgi("/late", _echo_asgi())

    fresh = CoreApp()
    with pytest.raises(TypeError, match="ASGI callable"):
        fresh.mount_asgi("/x", "not-callable")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="ASGI callable"):
        fresh.group("/g").mount_asgi("/x", "not-callable")  # type: ignore[arg-type]
