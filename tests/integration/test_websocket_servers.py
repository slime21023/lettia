"""WebSocket handshakes and guards against real ASGI servers."""

import asyncio
from collections.abc import Iterator, Sequence
from typing import Protocol, override
from urllib.parse import urlsplit

import msgspec
import pytest
from wsproto import ConnectionType, WSConnection
from wsproto.events import (
    AcceptConnection,
    CloseConnection,
    RejectConnection,
    Request,
    TextMessage,
)

from lettia import App, Context, GuardSpec, Ok, RequestHead, WebSocket, op, public
from lettia.core import Unauthorized
from tests.integration.server_harness import SERVERS, serve

pytestmark = pytest.mark.server


class Caller(msgspec.Struct):
    name: str


class EchoMsg(msgspec.Struct):
    room: str
    sender: str
    text: str


ws_auth = GuardSpec[Caller]("ws_auth")


async def verify_ws_token(head: RequestHead) -> Caller:
    token = head.headers.get("authorization", "")
    if token != "Bearer ws-secret":
        raise Unauthorized("valid bearer token required")
    return Caller(name="ann")


class ServerWsApi(Protocol):
    @op.get("/healthz", guard=public)
    async def health(self, c: Context[None], req: None) -> Ok[str]: ...

    @op.websocket("/ws/public/{room}", guard=public)
    async def public_room(self, c: Context[None], ws: WebSocket) -> None: ...

    @op.websocket("/ws/secure/{room}", guard=ws_auth)
    async def secure_room(self, c: Context[Caller], ws: WebSocket) -> None: ...


class ServerWsService(ServerWsApi):
    @override
    async def health(self, c: Context[None], req: None) -> Ok[str]:
        return Ok("ok")

    @override
    async def public_room(self, c: Context[None], ws: WebSocket) -> None:
        await ws.accept()
        text = await ws.receive_text()
        await ws.send_json(
            EchoMsg(room=c.path_params["room"], sender="guest", text=text)
        )
        await ws.close()

    @override
    async def secure_room(self, c: Context[Caller], ws: WebSocket) -> None:
        await ws.accept()
        text = await ws.receive_text()
        await ws.send_json(
            EchoMsg(room=c.path_params["room"], sender=c.principal.name, text=text)
        )
        await ws.close()


ws_server_app = App(guards=[ws_auth.use(verify_ws_token)])
ws_server_app.mount(ServerWsService())


async def _ws_exchange(
    base_url: str,
    target: str,
    *,
    headers: Sequence[tuple[bytes, bytes]] = (),
    send_text: str | None = None,
) -> tuple[str, int | None, str | None]:
    """Perform a real TCP WebSocket handshake and optional text exchange via wsproto."""
    parsed = urlsplit(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    reader, writer = await asyncio.open_connection(host, port)
    conn = WSConnection(ConnectionType.CLIENT)
    try:
        req = Request(
            host=f"{host}:{port}",
            target=target,
            extra_headers=list(headers),
        )
        writer.write(conn.send(req))
        await writer.drain()

        accepted = False
        received: str | None = None
        while True:
            data = await asyncio.wait_for(reader.read(4096), timeout=5.0)
            if not data:
                break
            conn.receive_data(data)
            for event in conn.events():
                if isinstance(event, RejectConnection):
                    return ("rejected", event.status_code, None)
                if isinstance(event, AcceptConnection):
                    accepted = True
                    if send_text is not None:
                        writer.write(conn.send(TextMessage(data=send_text)))
                        await writer.drain()
                elif isinstance(event, TextMessage):
                    received = event.data
                elif isinstance(event, CloseConnection):
                    writer.write(conn.send(event.response()))
                    await writer.drain()
                    if not accepted:
                        return ("closed", event.code, None)
                    return ("accepted", event.code, received)
        return ("accepted" if accepted else "closed", None, received)
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.fixture(scope="module", params=SERVERS)
def ws_base_url(request: pytest.FixtureRequest) -> Iterator[str]:
    target = "tests.integration.test_websocket_servers:ws_server_app"
    with serve(request.param, target, "/healthz") as url:
        yield url


async def test_server_websocket_public_handshake_and_json_echo(
    ws_base_url: str,
) -> None:
    outcome, code, payload = await _ws_exchange(
        ws_base_url, "/ws/public/lobby", send_text="hello"
    )

    assert outcome == "accepted"
    assert code == 1000
    assert payload is not None
    assert msgspec.json.decode(payload, type=EchoMsg) == EchoMsg(
        room="lobby", sender="guest", text="hello"
    )


async def test_server_websocket_guard_rejects_unauthenticated_and_allows_authorized(
    ws_base_url: str,
) -> None:
    denied_outcome, denied_code, _ = await _ws_exchange(ws_base_url, "/ws/secure/vip")
    assert (denied_outcome, denied_code) in {("rejected", 401), ("closed", 4401)}

    ok_outcome, ok_code, payload = await _ws_exchange(
        ws_base_url,
        "/ws/secure/vip",
        headers=[(b"authorization", b"Bearer ws-secret")],
        send_text="secret-hi",
    )
    assert ok_outcome == "accepted"
    assert ok_code == 1000
    assert payload is not None
    assert msgspec.json.decode(payload, type=EchoMsg) == EchoMsg(
        room="vip", sender="ann", text="secret-hi"
    )
