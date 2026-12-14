"""Adapter to run standard ASGI 3.0 middleware inside Lettia's middleware stack."""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Concatenate, cast

from lettia.core.asgi import (
    ASGIApp,
    Message,
    Receive,
    Send,
    _body_chunks,  # pyright: ignore[reportPrivateUsage]
    _send_response,  # pyright: ignore[reportPrivateUsage]
)
from lettia.core.context import Context
from lettia.core.errors import ClientDisconnect
from lettia.core.handler import Handler, Middleware
from lettia.core.headers import MutableHeaders
from lettia.core.request import Request
from lettia.core.response import Response


@dataclass(slots=True)
class _BridgeState:
    context: Context
    original_scope: dict[str, Any]
    bridge_receive: Receive
    inner_response: Response | None = None
    watch_disconnect: bool = False
    after_send: Callable[[], None] | None = None


_active_bridge: ContextVar[_BridgeState | None] = ContextVar(
    "lettia_asgi_middleware_bridge", default=None
)


def _request_scope(request: Request) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": request.method,
        "scheme": request.scheme,
        "root_path": request.root_path,
        "path": request.path,
        "raw_path": request.raw_path,
        "query_string": request._query_string,  # pyright: ignore[reportPrivateUsage]
        "headers": list(request._raw_headers),  # pyright: ignore[reportPrivateUsage]
        "client": request.client,
        "server": request._server,  # pyright: ignore[reportPrivateUsage]
    }


def _scope_changed(original: dict[str, Any], updated: Any) -> bool:
    for key in (
        "method",
        "scheme",
        "root_path",
        "path",
        "raw_path",
        "query_string",
        "headers",
        "client",
        "server",
    ):
        if updated.get(key) != original.get(key):
            return True
    return False


def _make_bridge_receive(request: Request, disconnected: asyncio.Event) -> Receive:
    cached = request._cached  # pyright: ignore[reportPrivateUsage]
    body_iter: AsyncIterator[bytes] | None = None
    body_done = False

    async def receive() -> Message:
        nonlocal body_iter, body_done
        if body_done:
            await disconnected.wait()
            return {"type": "http.disconnect"}
        if cached is not None:
            body_done = True
            return {"type": "http.request", "body": cached, "more_body": False}
        if body_iter is None:
            body_iter = request.stream()
        try:
            chunk = await anext(body_iter)
        except StopAsyncIteration:
            body_done = True
            return {"type": "http.request", "body": b"", "more_body": False}
        except ClientDisconnect:
            body_done = True
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": chunk, "more_body": True}

    return receive


def _rebuild_request(
    original: Request,
    child_scope: Any,
    child_receive: Receive,
    same_receive: bool,
) -> Request:
    client = child_scope.get("client")
    body_source = (
        original._source  # pyright: ignore[reportPrivateUsage]
        if same_receive
        else _body_chunks(child_receive)
    )
    rebuilt = Request(
        method=child_scope["method"],
        path=child_scope["path"],
        raw_path=child_scope.get("raw_path") or None,
        root_path=child_scope.get("root_path", ""),
        query_string=child_scope.get("query_string", b""),
        headers=list(child_scope.get("headers", ())),
        client=(client[0], client[1]) if client else None,
        scheme=child_scope.get("scheme", "http"),
        server=child_scope.get("server"),
        allowed_hosts=original._allowed_hosts,  # pyright: ignore[reportPrivateUsage]
        body=body_source,
        max_body_size=original._max_body_size,  # pyright: ignore[reportPrivateUsage]
    )
    if same_receive:
        rebuilt._mode = original._mode  # pyright: ignore[reportPrivateUsage]
        rebuilt._cached = original._cached  # pyright: ignore[reportPrivateUsage]
    return rebuilt


def from_asgi_middleware[**P](
    middleware_factory: Callable[Concatenate[ASGIApp, P], ASGIApp],
    *args: P.args,
    **kwargs: P.kwargs,
) -> Middleware:
    """Adapt a standard ASGI 3.0 middleware into a Lettia :data:`Middleware`.

    ``middleware_factory`` is called once per wrapped handler at ``app.build()``
    time with ``(inner_asgi, *args, **kwargs)``. This supports both middleware
    classes (``from_asgi_middleware(GZipMiddleware, minimum_size=500)``) and
    one-argument factories (``from_asgi_middleware(lambda app: MyMW(app))``).

    Preserves multi-valued headers, streamed response bodies without full
    buffering, ``watch_disconnect``, ``after_send``, and ``ClientDisconnect``
    propagation. Prefer wrapping ``App`` directly when the middleware applies
    globally to the whole application.
    """
    if not callable(middleware_factory):
        raise TypeError(
            "from_asgi_middleware expects a callable ASGI middleware factory, "
            f"got {middleware_factory!r}"
        )

    def wrap(next_handler: Handler) -> Handler:
        async def inner_asgi(
            child_scope: Any, child_receive: Receive, child_send: Send
        ) -> None:
            state = _active_bridge.get()
            if state is None:
                raise RuntimeError("ASGI middleware invoked outside an active request")
            c = state.context
            same_receive = child_receive is state.bridge_receive
            if not same_receive or _scope_changed(state.original_scope, child_scope):
                c.request = _rebuild_request(
                    c.request, child_scope, child_receive, same_receive
                )
            inner_response = await next_handler(c)
            state.inner_response = inner_response
            state.watch_disconnect = inner_response.watch_disconnect
            state.after_send, inner_response.after_send = (
                inner_response.after_send,
                None,
            )
            await _send_response(inner_response, c.request.method == "HEAD", child_send)

        wrapped_asgi = middleware_factory(inner_asgi, *args, **kwargs)

        async def run(c: Context) -> Response:
            scope = _request_scope(c.request)
            disconnected = asyncio.Event()
            bridge_receive = _make_bridge_receive(c.request, disconnected)
            state = _BridgeState(
                context=c,
                original_scope={**scope, "headers": list(scope["headers"])},
                bridge_receive=bridge_receive,
            )

            started = asyncio.Event()
            status = 500
            raw_headers: list[tuple[bytes, bytes]] = []
            chunks: asyncio.Queue[tuple[bytes, bool]] = asyncio.Queue(maxsize=1)

            async def bridge_send(message: Message) -> None:
                nonlocal status, raw_headers
                msg_type = message["type"]
                if msg_type == "http.response.start":
                    status = int(message["status"])
                    raw_headers = [
                        (bytes(k), bytes(v)) for k, v in message.get("headers", ())
                    ]
                    started.set()
                elif msg_type == "http.response.body":
                    body = cast(bytes, message.get("body", b""))
                    more_body = bool(message.get("more_body", False))
                    await chunks.put((body, more_body))

            async def run_middleware() -> None:
                token = _active_bridge.set(state)
                try:
                    await wrapped_asgi(scope, bridge_receive, bridge_send)
                finally:
                    _active_bridge.reset(token)

            mw_task = asyncio.create_task(run_middleware())
            start_waiter = asyncio.create_task(started.wait())
            done, _ = await asyncio.wait(
                {start_waiter, mw_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if not started.is_set():
                start_waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await start_waiter
                mw_task.result()
                raise RuntimeError(
                    "ASGI middleware finished without sending http.response.start"
                )
            if start_waiter not in done:
                start_waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await start_waiter

            headers = MutableHeaders(raw_headers)

            # Fast path: single-chunk response already queued and complete.
            pending: tuple[bytes, bool] | None = None
            if not state.watch_disconnect and not chunks.empty():
                first_body, more_body = chunks.get_nowait()
                if not more_body:
                    try:
                        await mw_task
                    finally:
                        disconnected.set()
                    return Response(
                        status,
                        first_body,
                        headers,
                        after_send=state.after_send,
                    )
                pending = (first_body, True)

            async def stream_body() -> AsyncIterator[bytes]:
                nonlocal pending
                try:
                    while True:
                        if pending is not None:
                            chunk, more_body = pending
                            pending = None
                        elif not chunks.empty():
                            chunk, more_body = chunks.get_nowait()
                        elif mw_task.done():
                            mw_task.result()
                            break
                        else:
                            get_task = asyncio.create_task(chunks.get())
                            finished, _ = await asyncio.wait(
                                {get_task, mw_task},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if get_task in finished:
                                chunk, more_body = get_task.result()
                            else:
                                get_task.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await get_task
                                if not chunks.empty():
                                    chunk, more_body = chunks.get_nowait()
                                else:
                                    mw_task.result()
                                    break
                        if chunk:
                            yield chunk
                        if not more_body:
                            break
                    await mw_task
                finally:
                    disconnected.set()
                    if not mw_task.done():
                        mw_task.cancel()
                        with contextlib.suppress(BaseException):
                            await mw_task

            return Response(
                status,
                stream_body(),
                headers,
                watch_disconnect=state.watch_disconnect,
                after_send=state.after_send,
            )

        return run

    return wrap
