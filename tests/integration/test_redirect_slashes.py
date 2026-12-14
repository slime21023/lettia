"""Integration tests for opt-in trailing-slash redirects (``redirect_slashes``)."""

from collections.abc import MutableMapping
from pathlib import Path
from typing import Any, Protocol, override

import pytest

from lettia import App, Context, Ok, op, public
from lettia.core import App as CoreApp
from lettia.core import Context as CoreContext
from lettia.core import Message, Receive, Response, Send
from lettia.extensions.staticfiles import StaticFiles
from lettia.middleware import request_id
from lettia.testing import TestClient


async def test_redirect_slashes_is_off_by_default() -> None:
    app = CoreApp()

    async def users(c: CoreContext) -> Response:
        return c.text(200, "users")

    app.get("/users", users)

    async with TestClient(app) as client:
        assert (await client.get("/users")).status_code == 200
        assert (await client.get("/users/")).status_code == 404


@pytest.mark.parametrize(
    ("setting", "expected_status"), [(True, 307), (307, 307), (308, 308)]
)
async def test_redirect_slashes_redirects_both_ways_preserving_method_and_query(
    setting: Any, expected_status: int
) -> None:
    app = CoreApp(redirect_slashes=setting)
    app.use(request_id(generate=lambda: "rid-1"))

    async def ok(c: CoreContext) -> Response:
        return c.text(200, f"{c.request.method}:{c.request.path}")

    app.get("/users", ok)
    app.post("/items/", ok)
    app.get("/files/{name}", ok)

    async with TestClient(app) as client:
        # /users/ -> /users (GET & HEAD, with query string)
        r_get = await client.get("/users/?page=2&sort=asc")
        assert r_get.status_code == expected_status
        assert r_get.headers["location"] == "/users?page=2&sort=asc"
        assert r_get.headers["x-request-id"] == "rid-1"

        r_head = await client.head("/users/?page=2")
        assert r_head.status_code == expected_status
        assert r_head.headers["location"] == "/users?page=2"
        assert r_head.content == b""

        # /items -> /items/ (non-GET POST preserves method via 307/308)
        r_post = await client.post("/items?dry_run=1", json={"a": 1})
        assert r_post.status_code == expected_status
        assert r_post.headers["location"] == "/items/?dry_run=1"

        # Wrong method for counterpart does not redirect (stays 404).
        r_wrong = await client.get("/items")
        assert r_wrong.status_code == 404

        # Unknown path stays 404.
        assert (await client.get("/missing/")).status_code == 404

        # Percent-encoded slash stays encoded in redirect Location.
        r_enc = await client.get("/files/a%2Fb/")
        assert r_enc.status_code == expected_status
        assert r_enc.headers["location"] == "/files/a%2Fb"


async def test_redirect_slashes_respects_root_path_and_contract_app() -> None:
    class DemoApi(Protocol):
        @op.get("/users", guard=public)
        async def list_users(self, c: Context[None], req: None) -> Ok[str]: ...

    class DemoService(DemoApi):
        @override
        async def list_users(self, c: Context[None], req: None) -> Ok[str]:
            return Ok("ok")

    app = App(redirect_slashes=308)
    app.mount(DemoService())

    async with TestClient(app, root_path="/api") as client:
        res = await client.get("/users/?active=true")

    assert res.status_code == 308
    assert res.headers["location"] == "/api/users?active=true"


async def test_redirect_slashes_blocks_open_redirect_payloads() -> None:
    app = CoreApp(redirect_slashes=True)

    async def root(c: CoreContext) -> Response:
        return c.text(200, "root")

    async def param(c: CoreContext) -> Response:
        return c.text(200, c.path_params["name"])

    app.get("/", root)
    app.get("/{name}", param)

    async def call_raw(
        raw_path: bytes, query: bytes = b""
    ) -> tuple[int, dict[bytes, bytes]]:
        sent: list[Message] = []

        async def receive() -> Message:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: Message) -> None:
            sent.append(message)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": raw_path.decode("latin-1"),
                "raw_path": raw_path,
                "query_string": query,
                "headers": [],
            },
            receive,
            send,
        )
        start = next(m for m in sent if m["type"] == "http.response.start")
        return int(start["status"]), dict(start["headers"])

    for payload in (
        b"//evil.com",
        b"//evil.com/",
        b"///evil.com/",
        b"//",
        b"/\\evil.com/",
    ):
        status, headers = await call_raw(payload)
        assert status == 404, f"expected 404 for {payload!r}, got {status} {headers}"
        assert b"location" not in headers

    # Query string with CRLF is also refused rather than injected.
    status_crlf, headers_crlf = await call_raw(b"/foo", b"a=1\r\nX-Evil: 1")
    assert status_crlf == 200  # /foo matched directly; test counterpart with CRLF:
    app2 = CoreApp(redirect_slashes=True)
    app2.get("/bar/", root)
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await app2(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/bar",
            "raw_path": b"/bar",
            "query_string": b"a=1\r\nX-Evil: 1",
            "headers": [],
        },
        receive,
        send,
    )
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 404


async def test_redirect_slashes_does_not_interfere_with_wildcards_static_or_mounts(
    tmp_path: Path,
) -> None:
    (tmp_path / "hello.txt").write_text("hi", encoding="utf-8")

    async def sub_app(
        scope: MutableMapping[str, Any], receive: Receive, send: Send
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": f"sub:{scope['path']}".encode(),
                "more_body": False,
            }
        )

    app = CoreApp(redirect_slashes=True)

    async def files_wild(c: CoreContext) -> Response:
        return c.text(200, f"wild:{c.path_params['*']}")

    app.get("/wild/*", files_wild)
    StaticFiles.mount(app, "/static", tmp_path)
    app.mount_asgi("/sub", sub_app)

    async with TestClient(app) as client:
        # Wildcard /wild/* must NOT cause /wild to redirect to /wild/.
        assert (await client.get("/wild")).status_code == 404
        assert (await client.get("/wild/a")).text == "wild:a"
        # StaticFiles serves /static/hello.txt without redirect interference.
        assert (await client.get("/static/hello.txt")).text == "hi"
        assert (await client.get("/static")).status_code == 404
        # Mounted sub-app handles /sub and /sub/ directly.
        assert (await client.get("/sub")).text == "sub:/"
        assert (await client.get("/sub/")).text == "sub:/"


def test_redirect_slashes_rejects_invalid_status_at_construction() -> None:
    for bad in (301, 302, 200, "yes"):
        with pytest.raises(ValueError, match="redirect_slashes"):
            CoreApp(redirect_slashes=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="redirect_slashes"):
            App(redirect_slashes=bad)  # type: ignore[arg-type]
