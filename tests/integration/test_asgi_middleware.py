"""Integration tests for ``from_asgi_middleware``."""

import asyncio
from collections.abc import AsyncIterator, MutableMapping
from typing import Any, Protocol, override

import msgspec
import pytest
from starlette.middleware.gzip import GZipMiddleware

from lettia import App, Context, Ok, op, public
from lettia.core import (
    App as CoreApp,
)
from lettia.core import (
    ASGIApp,
    ClientDisconnect,
    Handler,
    Message,
    Receive,
    Response,
    Send,
    from_asgi_middleware,
)
from lettia.core import (
    Context as CoreContext,
)
from lettia.extensions.sse import EventStream, ServerSentEvent
from lettia.extensions.tasks import BackgroundTasks, BackgroundTasksMiddleware
from lettia.testing import TestClient


def _header_middleware(name: bytes, value: bytes) -> Any:
    class HeaderMW:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(
            self, scope: MutableMapping[str, Any], receive: Receive, send: Send
        ) -> None:
            async def wrapped_send(message: MutableMapping[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", ()))
                    headers.append((name, value))
                    message = {**message, "headers": headers}
                await send(message)

            await self.app(scope, receive, wrapped_send)

    return HeaderMW


async def test_from_asgi_middleware_works_in_app_group_and_contract_mount() -> None:
    class DemoApi(Protocol):
        @op.get("/big", guard=public)
        async def big(self, c: Context[None], req: None) -> Ok[str]: ...

        @op.get("/plain", guard=public)
        async def plain(self, c: Context[None], req: None) -> Ok[str]: ...

    class DemoService(DemoApi):
        @override
        async def big(self, c: Context[None], req: None) -> Ok[str]:
            return Ok("x" * 2000)

        @override
        async def plain(self, c: Context[None], req: None) -> Ok[str]:
            return Ok("ok")

    app = App()
    app.use(from_asgi_middleware(_header_middleware(b"x-app", b"1")))
    grp = app.group("/v1", from_asgi_middleware(_header_middleware(b"x-group", b"2")))
    grp.mount(
        DemoService(),
        middleware={
            DemoApi.big: [
                from_asgi_middleware(GZipMiddleware, minimum_size=100),
            ]
        },
    )

    async with TestClient(app) as client:
        res_big = await client.get("/v1/big", headers={"accept-encoding": "gzip"})
        res_plain = await client.get("/v1/plain", headers={"accept-encoding": "gzip"})

    assert res_big.status_code == 200
    assert res_big.headers["content-encoding"] == "gzip"
    assert res_big.headers["x-app"] == "1"
    assert res_big.headers["x-group"] == "2"
    assert res_big.json() == "x" * 2000

    assert res_plain.status_code == 200
    assert "content-encoding" not in res_plain.headers
    assert res_plain.headers["x-app"] == "1"
    assert res_plain.headers["x-group"] == "2"
    assert res_plain.json() == "ok"


async def test_from_asgi_middleware_preserves_body_headers_and_multi_set_cookie() -> (
    None
):
    class InjectAndReadMW:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(
            self, scope: MutableMapping[str, Any], receive: Receive, send: Send
        ) -> None:
            # Mutate scope["headers"] in place and wrap receive to transform body.
            scope["headers"].append((b"x-injected", b"from-mw"))
            chunks: list[bytes] = []
            while True:
                msg = await receive()
                chunks.append(msg.get("body", b""))
                if not msg.get("more_body", False):
                    break
            transformed = b"".join(chunks).upper()
            sent_body = False

            async def wrapped_receive() -> Message:
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {
                        "type": "http.request",
                        "body": transformed,
                        "more_body": False,
                    }
                return {"type": "http.disconnect"}

            await self.app(scope, wrapped_receive, send)

    app = CoreApp()

    # Outer Lettia middleware reads and caches body before ASGI middleware runs.
    def read_outer(next_: Handler) -> Handler:
        async def run(c: CoreContext) -> Response:
            _ = await c.request.body()
            return await next_(c)

        return run

    app.use(read_outer, from_asgi_middleware(InjectAndReadMW))

    async def echo(c: CoreContext) -> Response:
        body = (await c.request.body()).decode()
        res = c.text(200, f"{c.request.headers.get('x-injected')}:{body}")
        res.set_cookie("a", "1")
        res.set_cookie("b", "2")
        return res

    app.post("/echo", echo)

    async with TestClient(app) as client:
        res = await client.post("/echo", content=b"hello")

    assert res.status_code == 200
    assert res.text == "from-mw:HELLO"
    set_cookies = res.headers.get_list("set-cookie")
    assert len(set_cookies) == 2
    assert any(cookie.startswith("a=1;") for cookie in set_cookies)
    assert any(cookie.startswith("b=2;") for cookie in set_cookies)


async def test_from_asgi_middleware_streams_sse_and_closes_on_disconnect() -> None:
    class Tick(msgspec.Struct):
        n: int

    first_sent = asyncio.Event()
    closed = asyncio.Event()
    after_send_ran = False

    class StreamApi(Protocol):
        @op.get("/events", guard=public)
        async def events(self, c: Context[None], req: None) -> EventStream[Tick]: ...

    class StreamService(StreamApi):
        @override
        async def events(self, c: Context[None], req: None) -> EventStream[Tick]:
            async def gen() -> AsyncIterator[ServerSentEvent[Tick]]:
                try:
                    yield ServerSentEvent(Tick(1))
                    first_sent.set()
                    await asyncio.sleep(60)
                    yield ServerSentEvent(Tick(2))
                finally:
                    closed.set()

            return EventStream(gen())

    def mark_after_send(next_: Handler) -> Handler:
        async def run(c: CoreContext) -> Response:
            res = await next_(c)
            prev = res.after_send

            def hook() -> None:
                nonlocal after_send_ran
                after_send_ran = True
                if prev is not None:
                    prev()

            res.after_send = hook
            return res

        return run

    app = App()
    app.use(from_asgi_middleware(_header_middleware(b"x-stream", b"ok")))
    app.mount(StreamService(), middleware={StreamApi.events: [mark_after_send]})

    disconnect_now = asyncio.Event()
    received_chunks: list[bytes] = []
    start_seen = asyncio.Event()

    async def receive() -> Message:
        await disconnect_now.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = dict(message["headers"])
            assert headers[b"x-stream"] == b"ok"
            start_seen.set()
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            if body:
                received_chunks.append(body)

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"",
        "headers": [],
    }
    task = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(start_seen.wait(), timeout=2.0)
    await asyncio.wait_for(first_sent.wait(), timeout=2.0)
    # Give the event loop a moment to deliver the first SSE frame without buffering.
    for _ in range(10):
        if any(b'"n":1' in chunk for chunk in received_chunks):
            break
        await asyncio.sleep(0.01)
    assert any(b'"n":1' in chunk for chunk in received_chunks)

    disconnect_now.set()
    await asyncio.wait_for(closed.wait(), timeout=2.0)
    await asyncio.wait_for(task, timeout=2.0)
    assert after_send_ran is False


async def test_from_asgi_middleware_preserves_after_send_and_short_circuit() -> None:
    ran: list[str] = []

    class ConditionalBlockMW:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(
            self, scope: MutableMapping[str, Any], receive: Receive, send: Send
        ) -> None:
            headers = dict(scope.get("headers", ()))
            if headers.get(b"x-block") == b"1":
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [(b"content-type", b"text/plain")],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"blocked",
                        "more_body": False,
                    }
                )
                return
            await self.app(scope, receive, send)

    app = CoreApp()
    bg = BackgroundTasksMiddleware(app)
    app.use(bg, from_asgi_middleware(ConditionalBlockMW))

    async def work(c: CoreContext) -> Response:
        BackgroundTasks.of(c).add_task(lambda: ran.append("task"))
        return c.text(200, "done")

    app.get("/work", work)

    async with TestClient(app) as client:
        ok = await client.get("/work")
        blocked = await client.get("/work", headers={"x-block": "1"})

    assert (ok.status_code, ok.text) == (200, "done")
    assert (blocked.status_code, blocked.text) == (403, "blocked")
    assert ran == ["task"]


async def test_from_asgi_middleware_converts_errors_for_outer_middleware() -> None:
    seen_statuses: list[int] = []

    class BrokenMW:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(
            self, scope: MutableMapping[str, Any], receive: Receive, send: Send
        ) -> None:
            raise RuntimeError("middleware boom")

    class DisconnectMW:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(
            self, scope: MutableMapping[str, Any], receive: Receive, send: Send
        ) -> None:
            raise ClientDisconnect

    def outer_observer(next_: Handler) -> Handler:
        async def run(c: CoreContext) -> Response:
            res = await next_(c)
            seen_statuses.append(res.status)
            res.headers.set("x-outer", "saw-response")
            return res

        return run

    app = CoreApp()
    app.use(outer_observer)

    async def ok(c: CoreContext) -> Response:
        return c.text(200, "ok")

    app.get("/broken", ok, middleware=[from_asgi_middleware(BrokenMW)])
    app.get("/disc", ok, middleware=[from_asgi_middleware(DisconnectMW)])

    async with TestClient(app) as client:
        res = await client.get("/broken")

    assert res.status_code == 500
    assert res.headers["x-outer"] == "saw-response"
    assert seen_statuses == [500]

    # ClientDisconnect propagates cleanly without sending a response.
    sent: list[Message] = []

    async def noop_receive() -> Message:
        return {"type": "http.disconnect"}

    async def record_send(message: Message) -> None:
        sent.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/disc",
            "raw_path": b"/disc",
            "query_string": b"",
            "headers": [],
        },
        noop_receive,
        record_send,
    )
    assert sent == []


def test_from_asgi_middleware_rejects_non_callable() -> None:
    with pytest.raises(TypeError, match="callable"):
        from_asgi_middleware("nope")  # type: ignore[arg-type]
