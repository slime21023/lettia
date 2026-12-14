"""ASGI adapter: builds the request, runs the handler, serializes the response."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, MutableMapping
from typing import Any, cast

from lettia.core.context import Context
from lettia.core.errors import ClientDisconnect
from lettia.core.handler import Handler
from lettia.core.hosts import HostPolicy
from lettia.core.request import DEFAULT_MAX_BODY_SIZE, Request
from lettia.core.response import Response

type Scope = Mapping[str, Any]
type Message = MutableMapping[str, Any]
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]
type ASGIApp = Callable[[MutableMapping[str, Any], Receive, Send], Awaitable[None]]
type _ReadOnlyASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]
type LifespanStep = Callable[[], Awaitable[str | None]]

logger = logging.getLogger("lettia")


def asgi_app(
    handler: Handler,
    *,
    max_body_size: int | None = DEFAULT_MAX_BODY_SIZE,
    context_class: type[Context] = Context,
    allowed_hosts: HostPolicy | None = None,
) -> _ReadOnlyASGIApp:
    """Wrap ``handler`` as an ASGI application for HTTP requests.

    Errors raised by the handler propagate: converting them to responses is the
    job of ``App``'s error handler, which sits above this adapter.
    """

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            raise NotImplementedError(f"unsupported ASGI scope: {scope['type']}")
        client = scope.get("client")
        request = Request(
            method=scope["method"],
            path=scope["path"],
            raw_path=scope.get("raw_path") or None,
            root_path=scope.get("root_path", ""),
            query_string=scope.get("query_string", b""),
            headers=scope["headers"],
            client=(client[0], client[1]) if client else None,
            scheme=scope.get("scheme", "http"),
            server=scope.get("server"),
            allowed_hosts=allowed_hosts,
            body=_body_chunks(receive),
            max_body_size=max_body_size,
        )
        response = await handler(context_class(request))
        if response.watch_disconnect and _is_monitorable(response, request.method):
            await _send_monitored_response(response, send, receive, request)
        else:
            await _send_response(response, request.method == "HEAD", send)
        after_send, response.after_send = response.after_send, None
        if after_send is not None:
            try:
                after_send()
            except Exception:
                logger.exception("an after-send callback failed")

    return app


async def run_lifespan(
    receive: Receive,
    send: Send,
    *,
    start: LifespanStep,
    stop: LifespanStep,
) -> None:
    """Drive the ASGI lifespan protocol using ``start`` and ``stop`` steps.

    Each step returns ``None`` when it succeeds or a failure message string.
    """
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            failure = await start()
            if failure is not None:
                await send({"type": "lifespan.startup.failed", "message": failure})
                return
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            failure = await stop()
            if failure is not None:
                await send({"type": "lifespan.shutdown.failed", "message": failure})
            else:
                await send({"type": "lifespan.shutdown.complete"})
            return


async def _body_chunks(receive: Receive) -> AsyncIterator[bytes]:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise ClientDisconnect
        yield message.get("body", b"")
        if not message.get("more_body", False):
            return


def _has_no_body(status: int) -> bool:
    return status < 200 or status in (204, 304)


async def _send_response(response: Response, is_head: bool, send: Send) -> None:
    body = response.body
    headers = response.headers.raw
    drop_body = is_head or _has_no_body(response.status)

    if body is None or isinstance(body, bytes):
        if not _has_no_body(response.status) and not any(
            name == b"content-length" for name, _ in headers
        ):
            headers = [*headers, (b"content-length", str(len(body or b"")).encode())]
        await send(
            {
                "type": "http.response.start",
                "status": response.status,
                "headers": headers,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"" if drop_body or body is None else body,
                "more_body": False,
            }
        )
        return

    try:
        await send(
            {
                "type": "http.response.start",
                "status": response.status,
                "headers": headers,
            }
        )
        if not drop_body:
            async for chunk in body:
                await send(
                    {"type": "http.response.body", "body": chunk, "more_body": True}
                )
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    finally:
        await _aclose(body)


def _is_monitorable(response: Response, method: str) -> bool:
    body = response.body
    return (
        body is not None
        and not isinstance(body, bytes)
        and method != "HEAD"
        and not _has_no_body(response.status)
    )


async def _send_monitored_response(
    response: Response, send: Send, receive: Receive, request: Request
) -> None:
    """Send a streamed body while watching ``receive`` for a disconnect.

    Raises ``ClientDisconnect`` when the client leaves before the final body
    message is being sent. The adapter owns ``receive`` from here on.
    """
    body = cast(AsyncIterator[bytes], response.body)  # checked by the caller
    headers = response.headers.raw
    finishing = False

    async def pump() -> None:
        nonlocal finishing
        await send(
            {
                "type": "http.response.start",
                "status": response.status,
                "headers": headers,
            }
        )
        async for chunk in body:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        finishing = True
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def watch() -> None:
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return

    children: list[asyncio.Future[None]] = []
    try:
        await request._release_body()  # pyright: ignore[reportPrivateUsage]
        pump_task = asyncio.ensure_future(pump())
        children.append(pump_task)
        watch_task = asyncio.ensure_future(watch())
        children.append(watch_task)
        await asyncio.wait(children, return_when=asyncio.FIRST_COMPLETED)
        if pump_task.done():
            pump_task.result()
        else:
            watch_task.result()  # a watcher failure is not a disconnect
            if not finishing:
                raise ClientDisconnect
            await pump_task  # the final send decides success
    finally:
        try:
            await _stop_children(children)
        finally:
            await _aclose(body)


async def _stop_children(children: list[asyncio.Future[None]]) -> None:
    pending = [child for child in children if not child.done()]
    for child in pending:
        child.cancel()
    if pending:
        await asyncio.wait(pending)
    for child in children:
        if child.done() and not child.cancelled():
            child.exception()


async def _aclose(body: AsyncIterator[bytes]) -> None:
    aclose = getattr(body, "aclose", None)
    if aclose is not None:
        await aclose()
