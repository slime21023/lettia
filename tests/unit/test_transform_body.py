"""Unit and integration tests for ``transform_body``."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any, Protocol, override

import msgspec
import pytest

from lettia import App, Context, Ok, op, public
from lettia.core import (
    App as CoreApp,
)
from lettia.core import (
    Context as CoreContext,
)
from lettia.core import (
    Handler,
    Message,
    Response,
    transform_body,
)
from lettia.extensions.sse import EventStream, ServerSentEvent
from lettia.extensions.tasks import BackgroundTasks, BackgroundTasksMiddleware
from lettia.testing import TestClient


async def _upper(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    async for chunk in chunks:
        yield chunk.upper()


async def _bracket(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    yield b"["
    async for chunk in chunks:
        yield chunk
    yield b"]"


async def test_transform_body_transforms_bytes_and_streams_and_composes() -> None:
    app = CoreApp()

    def decorate(next_: Handler) -> Handler:
        async def run(c: CoreContext) -> Response:
            res = await next_(c)
            transform_body(res, _upper)
            return transform_body(res, _bracket)

        return run

    app.use(decorate)

    async def plain(c: CoreContext) -> Response:
        res = c.text(200, "hello")
        res.headers.set("content-length", "5")
        return res

    async def streamed(c: CoreContext) -> Response:
        async def gen() -> AsyncIterator[bytes]:
            yield b"foo"
            yield b"-bar"

        return c.stream(200, gen(), "text/plain")

    app.get("/plain", plain)
    app.get("/stream", streamed)

    async with TestClient(app) as client:
        r_plain = await client.get("/plain")
        r_stream = await client.get("/stream")

    assert r_plain.status_code == 200
    assert r_plain.text == "[HELLO]"
    assert "content-length" not in r_plain.headers

    assert r_stream.status_code == 200
    assert r_stream.text == "[FOO-BAR]"


async def test_transform_body_leaves_bodiless_responses_untouched_and_closes_on_head() -> (  # noqa: E501
    None
):
    closed = False
    transform_called = False

    async def track_transform(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        nonlocal transform_called
        transform_called = True
        async for chunk in chunks:
            yield chunk.upper()

    # None / 204 / 304 stay untouched.
    r_none = Response(200, None)
    assert transform_body(r_none, track_transform).body is None
    r_204 = Response(204, b"ignored")
    assert transform_body(r_204, track_transform).body == b"ignored"
    r_304 = Response(304, b"ignored")
    assert transform_body(r_304, track_transform).body == b"ignored"
    assert transform_called is False

    # HEAD closes the underlying source without running the transform.
    app = CoreApp()

    def wrap(next_: Handler) -> Handler:
        async def run(c: CoreContext) -> Response:
            return transform_body(await next_(c), track_transform)

        return run

    app.use(wrap)

    class ClosableStream:
        def __aiter__(self) -> "ClosableStream":
            return self

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def stream_route(c: CoreContext) -> Response:
        return c.stream(200, ClosableStream(), "text/plain")

    app.get("/s", stream_route)

    async with TestClient(app) as client:
        res = await client.head("/s")

    assert res.status_code == 200
    assert res.content == b""
    assert closed is True
    assert transform_called is False


async def test_transform_body_closes_source_on_early_break_and_errors() -> None:
    source_closed = 0

    def make_source(*, fail_second: bool = False) -> AsyncIterator[bytes]:
        async def gen() -> AsyncIterator[bytes]:
            nonlocal source_closed
            try:
                yield b"one"
                if fail_second:
                    raise RuntimeError("source boom")
                yield b"two"
            finally:
                source_closed += 1

        return gen()

    async def take_one(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            yield chunk
            break

    r1 = transform_body(Response(200, make_source()), take_one)
    assert r1.body is not None and not isinstance(r1.body, bytes)
    out = [chunk async for chunk in r1.body]
    assert out == [b"one"]
    assert source_closed == 1

    async def fail_mid_stream(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            yield chunk
            raise RuntimeError("transform boom")

    r2 = transform_body(Response(200, make_source()), fail_mid_stream)
    assert r2.body is not None and not isinstance(r2.body, bytes)
    with pytest.raises(RuntimeError, match="transform boom"):
        _ = [chunk async for chunk in r2.body]
    assert source_closed == 2

    r3 = transform_body(Response(200, make_source(fail_second=True)), _upper)
    assert r3.body is not None and not isinstance(r3.body, bytes)
    with pytest.raises(RuntimeError, match="source boom"):
        _ = [chunk async for chunk in r3.body]
    assert source_closed == 3


async def test_transform_body_preserves_after_send_and_watch_disconnect() -> None:
    class Tick(msgspec.Struct):
        n: int

    ran: list[str] = []
    source_closed = asyncio.Event()
    transform_closed = asyncio.Event()
    first_sent = asyncio.Event()

    async def observe_transform(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        try:
            async for chunk in chunks:
                yield chunk
        finally:
            transform_closed.set()

    # 1. Normal completion preserves BackgroundTasks / after_send.
    app_bg = CoreApp()
    bg = BackgroundTasksMiddleware(app_bg)

    def upper_mw(next_: Handler) -> Handler:
        async def run(c: CoreContext) -> Response:
            return transform_body(await next_(c), _upper)

        return run

    app_bg.use(bg, upper_mw)

    async def work(c: CoreContext) -> Response:
        BackgroundTasks.of(c).add_task(lambda: ran.append("done"))
        return c.text(200, "ok")

    app_bg.get("/work", work)

    async with TestClient(app_bg) as client:
        res = await client.get("/work")
    assert (res.status_code, res.text) == (200, "OK")
    assert ran == ["done"]

    # 2. Client disconnect with watch_disconnect=True closes transform & source
    #    and skips after_send.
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
                    source_closed.set()

            return EventStream(gen())

    def wrap_stream(next_: Handler) -> Handler:
        async def run(c: CoreContext) -> Response:
            res = await next_(c)
            prev = res.after_send

            def hook() -> None:
                nonlocal after_send_ran
                after_send_ran = True
                if prev is not None:
                    prev()

            res.after_send = hook
            return transform_body(res, observe_transform)

        return run

    app_sse = App()
    app_sse.mount(StreamService(), middleware={StreamApi.events: [wrap_stream]})

    disconnect_now = asyncio.Event()
    received: list[bytes] = []

    async def receive() -> Message:
        await disconnect_now.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.body":
            body = message.get("body", b"")
            if body:
                received.append(body)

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
    task = asyncio.create_task(app_sse(scope, receive, send))
    await asyncio.wait_for(first_sent.wait(), timeout=2.0)
    disconnect_now.set()
    await asyncio.wait_for(source_closed.wait(), timeout=2.0)
    await asyncio.wait_for(transform_closed.wait(), timeout=2.0)
    await asyncio.wait_for(task, timeout=2.0)
    assert after_send_ran is False


def test_transform_body_rejects_non_callable() -> None:
    with pytest.raises(TypeError, match="callable"):
        transform_body(Response(200, b"hi"), "nope")  # type: ignore[arg-type]


async def test_transform_body_works_with_contract_ok_response() -> None:
    class EchoApi(Protocol):
        @op.get("/echo", guard=public)
        async def echo(self, c: Context[None], req: None) -> Ok[str]: ...

    class EchoService(EchoApi):
        @override
        async def echo(self, c: Context[None], req: None) -> Ok[str]:
            return Ok("hello")

    def upper_mw(next_: Handler) -> Handler:
        async def run(c: CoreContext) -> Response:
            return transform_body(await next_(c), _upper)

        return run

    app = App()
    app.mount(EchoService(), middleware={EchoApi.echo: [upper_mw]})

    async with TestClient(app) as client:
        res = await client.get("/echo")

    assert res.status_code == 200
    assert res.json() == "HELLO"
