"""Positive fixture: TestClient accepts App, wrapped apps, and third-party ASGI apps."""

from collections.abc import MutableMapping
from typing import Any

from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware

from lettia import App
from lettia.core import App as CoreApp
from lettia.core import ASGIApp, Receive, Send
from lettia.testing import TestClient


async def raw_asgi(
    scope: MutableMapping[str, Any], receive: Receive, send: Send
) -> None:
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b"", "more_body": False})


def check_test_client_types() -> None:
    app = App()
    core = CoreApp()
    wrapped: ASGIApp = GZipMiddleware(app)
    starlette_app = Starlette()

    _c1 = TestClient(app)
    _c2 = TestClient(core)
    _c3 = TestClient(wrapped)
    _c4 = TestClient(starlette_app, lifespan=False)
    _c5 = TestClient(raw_asgi, lifespan=False, root_path="/api")
    _ = (_c1, _c2, _c3, _c4, _c5)
