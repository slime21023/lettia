"""Integration tests for ASGI ecosystem interoperability and deployment recipes."""

from collections.abc import AsyncIterator, MutableMapping
from contextlib import asynccontextmanager
from typing import Any, Protocol, override

import msgspec
from starlette.applications import Starlette
from starlette.requests import Request as StarletteRequest
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route

from lettia import App, Context, Ok, Path, op, public
from lettia.core import ASGIApp, Receive, Send
from lettia.middleware import request_id
from lettia.testing import TestClient


class Item(msgspec.Struct):
    id: int
    name: str


class GetItemReq(msgspec.Struct):
    item_id: Path[int]


class CatalogApi(Protocol):
    @op.get("/items/{item_id}", guard=public)
    async def get_item(self, c: Context[None], req: GetItemReq) -> Ok[Item]: ...


class CatalogService(CatalogApi):
    @override
    async def get_item(self, c: Context[None], req: GetItemReq) -> Ok[Item]:
        return Ok(Item(id=req.item_id, name=f"item-{req.item_id}"))


async def test_observability_asgi_wrapper_and_metrics_mount_recipe() -> None:
    spans: list[tuple[str, str, int]] = []
    request_count = 0

    class TracingAndMetricsMiddleware:
        """Minimal ASGI 3.0 middleware mirroring OpenTelemetry / Prometheus wrappers."""

        def __init__(self, inner: ASGIApp) -> None:
            self.inner = inner

        async def __call__(
            self, scope: MutableMapping[str, Any], receive: Receive, send: Send
        ) -> None:
            nonlocal request_count
            if scope["type"] != "http":
                await self.inner(scope, receive, send)
                return
            status = 500

            async def record_send(message: MutableMapping[str, Any]) -> None:
                nonlocal status
                if message["type"] == "http.response.start":
                    status = int(message["status"])
                await send(message)

            await self.inner(scope, receive, record_send)
            request_count += 1
            spans.append((str(scope["method"]), str(scope["path"]), status))

    async def metrics_asgi(
        scope: MutableMapping[str, Any], receive: Receive, send: Send
    ) -> None:
        body = f"http_requests_total {request_count}\n".encode()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain; version=0.0.4")],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    app = App(title="Catalog", docs_url="/docs")
    app.use(request_id(generate=lambda: "trace-123"))
    app.mount(CatalogService())
    app.mount_asgi("/metrics", metrics_asgi)

    application: ASGIApp = TracingAndMetricsMiddleware(app)

    async with TestClient(application) as client:
        item_res = await client.get("/items/7")
        metrics_res = await client.get("/metrics")

    assert item_res.status_code == 200
    assert item_res.json() == {"id": 7, "name": "item-7"}
    assert item_res.headers["x-request-id"] == "trace-123"
    assert metrics_res.status_code == 200
    assert "http_requests_total 1" in metrics_res.text
    assert spans == [("GET", "/items/7", 200), ("GET", "/metrics", 200)]


async def test_bidirectional_coexistence_between_lettia_and_starlette() -> None:
    lifecycle_events: list[str] = []

    @asynccontextmanager
    async def legacy_lifespan(starlette_app: Starlette) -> AsyncIterator[None]:
        lifecycle_events.append("legacy-open")
        try:
            yield
        finally:
            lifecycle_events.append("legacy-close")

    async def legacy_endpoint(request: StarletteRequest) -> PlainTextResponse:
        return PlainTextResponse(f"legacy:{request.url.path}")

    legacy_app = Starlette(
        routes=[Route("/hello", legacy_endpoint)],
        lifespan=legacy_lifespan,
    )

    # 1. Lettia hosting Starlette with explicit lifespan wiring via app.lifespan(...).
    lettia_host = App(title="Hybrid Host")
    lettia_host.mount(CatalogService())
    lettia_host.mount_asgi("/legacy", legacy_app)

    @asynccontextmanager
    async def wire_legacy_lifespan() -> AsyncIterator[None]:
        async with legacy_app.router.lifespan_context(legacy_app):
            yield

    lettia_host.lifespan(wire_legacy_lifespan)

    async with TestClient(lettia_host) as client:
        assert (await client.get("/items/3")).json() == {"id": 3, "name": "item-3"}
        assert (await client.get("/legacy/hello")).text == "legacy:/hello"

    assert lifecycle_events == ["legacy-open", "legacy-close"]

    # 2. Starlette hosting Lettia under Mount("/v2", app=lettia_sub).
    lettia_sub = App(title="V2 API", docs_url="/docs", docs_ui="scalar")
    lettia_sub.mount(CatalogService())

    starlette_host = Starlette(
        routes=[
            Route("/legacy-root", legacy_endpoint),
            Mount("/v2", app=lettia_sub),
        ]
    )

    async with TestClient(starlette_host) as client:
        assert (await client.get("/legacy-root")).text == "legacy:/legacy-root"
        item_res = await client.get("/v2/items/9")
        docs_res = await client.get("/v2/docs")
        openapi_res = await client.get("/v2/openapi.json")

    assert item_res.status_code == 200
    assert item_res.json() == {"id": 9, "name": "item-9"}
    assert docs_res.status_code == 200
    assert "/v2/openapi.json" in docs_res.text
    assert openapi_res.status_code == 200
    assert openapi_res.json()["info"]["title"] == "V2 API"
