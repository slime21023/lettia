"""``App`` and ``Group``: route registration, middleware, errors and lifespan."""

import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass
from typing import Literal, cast

from lettia.core.asgi import ASGIApp, Receive, Scope, Send, asgi_app, run_lifespan
from lettia.core.context import Context
from lettia.core.errors import ClientDisconnect, HTTPError, StartupError
from lettia.core.handler import Handler, Middleware, WebSocketHandler
from lettia.core.hosts import HostPolicy
from lettia.core.mount_asgi import (
    MountedASGI,
    MountSpec,
    compile_mounts,
    encode_prefix,
    match_mount,
    rewrite_mount_scope,
    strip_raw_prefix,
)
from lettia.core.problem import ErrorHandler, default_error_handler, problem_response
from lettia.core.request import DEFAULT_MAX_BODY_SIZE, Request, raw_path_from
from lettia.core.response import Response
from lettia.core.router import Matched, MethodNotAllowed, Router
from lettia.core.websocket import WebSocket, WebSocketDisconnect, WebSocketState

type Hook = Callable[[], Awaitable[None]]
type StartupCheck = Callable[[], Iterable[str]]
type LifespanContext = Callable[[], AbstractAsyncContextManager[object]]
type _ScopeHandler = Callable[[Scope, Receive, Send], Awaitable[None]]

logger = logging.getLogger("lettia")


class _Routes(ABC):
    """The route-registration surface shared by ``App`` and ``Group``."""

    @abstractmethod
    def route(
        self,
        method: str,
        path: str,
        handler: Handler,
        *,
        middleware: Sequence[Middleware] = (),
    ) -> None: ...

    @abstractmethod
    def websocket(self, path: str, handler: WebSocketHandler) -> None: ...

    @abstractmethod
    def mount_asgi(self, prefix: str, app: ASGIApp) -> None: ...

    @abstractmethod
    def group(self, prefix: str, *middleware: Middleware) -> "Group": ...

    def get(
        self, path: str, handler: Handler, *, middleware: Sequence[Middleware] = ()
    ) -> None:
        self.route("GET", path, handler, middleware=middleware)

    def post(
        self, path: str, handler: Handler, *, middleware: Sequence[Middleware] = ()
    ) -> None:
        self.route("POST", path, handler, middleware=middleware)

    def put(
        self, path: str, handler: Handler, *, middleware: Sequence[Middleware] = ()
    ) -> None:
        self.route("PUT", path, handler, middleware=middleware)

    def patch(
        self, path: str, handler: Handler, *, middleware: Sequence[Middleware] = ()
    ) -> None:
        self.route("PATCH", path, handler, middleware=middleware)

    def delete(
        self, path: str, handler: Handler, *, middleware: Sequence[Middleware] = ()
    ) -> None:
        self.route("DELETE", path, handler, middleware=middleware)

    def options(
        self, path: str, handler: Handler, *, middleware: Sequence[Middleware] = ()
    ) -> None:
        self.route("OPTIONS", path, handler, middleware=middleware)


def _resolve_redirect_slashes(value: bool | Literal[307, 308]) -> int | None:
    if isinstance(value, bool):
        return 307 if value else None
    if value in (307, 308):
        return value
    raise ValueError(
        f"redirect_slashes must be False, True, 307, or 308, got {value!r}"
    )


def _has_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _trailing_slash_location(request: Request, router: Router) -> str | None:
    raw_path = request.raw_path
    if request.root_path:
        raw_path = strip_raw_prefix(raw_path, encode_prefix(request.root_path))
    if not raw_path.startswith(b"/") or raw_path == b"/" or raw_path.startswith(b"//"):
        return None
    alt_raw = raw_path[:-1] if raw_path.endswith(b"/") else raw_path + b"/"
    if not alt_raw or alt_raw.startswith(b"//"):
        return None
    if not isinstance(
        router.match(request.method, alt_raw, allow_wildcard=False), Matched
    ):
        return None
    alt_path = alt_raw.decode("latin-1")
    location = f"{request.root_path}{alt_path}" if request.root_path else alt_path
    if (
        not location.startswith("/")
        or location.startswith("//")
        or "\\" in location
        or _has_control(location)
    ):
        return None
    query = request._query_string  # pyright: ignore[reportPrivateUsage]
    if query:
        query_str = query.decode("latin-1")
        if _has_control(query_str):
            return None
        location = f"{location}?{query_str}"
    return location


def _route_middleware(middleware: Sequence[Middleware]) -> tuple[Middleware, ...]:
    if callable(middleware):
        raise TypeError("middleware must be a sequence of middleware, not one callable")
    return tuple(middleware)


@dataclass(frozen=True, slots=True)
class _RouteSpec:
    method: str
    path: str
    handler: Handler | WebSocketHandler
    middleware: tuple[Middleware, ...]


def _check_prefix(prefix: str) -> str:
    if not prefix.startswith("/") or prefix.endswith("/"):
        raise ValueError(
            f"invalid group prefix {prefix!r}: "
            "it must start with a slash and must not end with one"
        )
    return prefix


class _Registry:
    """What an app and all of its groups share while routes are being registered."""

    def __init__(self, *, debug: bool) -> None:
        self.debug = debug
        self.routes: list[_RouteSpec] = []
        self.mounts: list[MountSpec] = []
        self.problems: list[str] = []
        self.checks: list[StartupCheck] = []
        self.state: dict[str, object] = {}
        self.built = False

    def ensure_open(self) -> None:
        if self.built:
            raise RuntimeError("the app is already built; register before it starts")

    def register(self, spec: _RouteSpec) -> None:
        self.ensure_open()
        self.routes.append(spec)

    def register_mount(self, spec: MountSpec) -> None:
        self.ensure_open()
        self.mounts.append(spec)

    def add_problem(self, message: str) -> None:
        self.ensure_open()
        self.problems.append(message)

    def add_check(self, check: StartupCheck) -> None:
        self.ensure_open()
        self.checks.append(check)


class Group(_Routes):
    """Routes under a common prefix, with middleware that applies only to them."""

    def __init__(
        self, registry: _Registry, prefix: str, middleware: tuple[Middleware, ...]
    ) -> None:
        self._registry = registry
        self._prefix = prefix
        self._middleware = middleware

    def route(
        self,
        method: str,
        path: str,
        handler: Handler,
        *,
        middleware: Sequence[Middleware] = (),
    ) -> None:
        route_middleware = _route_middleware(middleware)
        if not path.startswith("/"):
            # Joined to the prefix it would still look valid ("/api" + "users").
            self._registry.add_problem(
                f"invalid path {path!r} in group {self._prefix!r}: "
                "it must start with '/'"
            )
            return
        self._registry.register(
            _RouteSpec(
                method,
                self._prefix + path,
                handler,
                (*self._middleware, *route_middleware),
            )
        )

    def websocket(self, path: str, handler: WebSocketHandler) -> None:
        if not path.startswith("/"):
            self._registry.add_problem(
                f"invalid path {path!r} in group {self._prefix!r}: "
                "it must start with '/'"
            )
            return
        self._registry.register(
            _RouteSpec("WEBSOCKET", self._prefix + path, handler, ())
        )

    def mount_asgi(self, prefix: str, app: ASGIApp) -> None:
        """Mount a standard ASGI 3.0 sub-application under ``self.prefix + prefix``."""
        if not callable(app):
            raise TypeError(f"mount_asgi expects an ASGI callable, got {app!r}")
        if not prefix.startswith("/"):
            self._registry.add_problem(
                f"invalid mount prefix {prefix!r} in group {self._prefix!r}: "
                "it must start with '/'"
            )
            return
        full_prefix = self._prefix if prefix == "/" else self._prefix + prefix
        self._registry.register_mount(MountSpec(full_prefix, app))

    def group(self, prefix: str, *middleware: Middleware) -> "Group":
        self._registry.ensure_open()
        return type(self)(
            self._registry,
            self._prefix + _check_prefix(prefix),
            (*self._middleware, *middleware),
        )

    @property
    def prefix(self) -> str:
        """The path prefix every route of this group is registered under."""
        return self._prefix

    @property
    def debug(self) -> bool:
        return self._registry.debug

    @property
    def state(self) -> dict[str, object]:
        """Storage shared with the app, for extensions built on top of Core."""
        return self._registry.state

    def add_startup_problem(self, message: str) -> None:
        """Record a problem that makes startup fail; ``build`` lists them all."""
        self._registry.add_problem(message)

    def add_startup_check(self, check: StartupCheck) -> None:
        """Run ``check`` when the app is built; it returns the problems it finds."""
        self._registry.add_check(check)


class App(_Routes):
    """An ASGI application.

    Routes, middleware and hooks are collected first and assembled once, by
    :meth:`build`, when the lifespan starts (or on the first request without
    one). Request handling then only looks up a route and calls its prebuilt
    chain: app middleware, group middleware, error conversion, handler.
    """

    _group_class: type[Group] = Group

    def __init__(
        self,
        *,
        debug: bool = False,
        error_handler: ErrorHandler | None = None,
        context_class: type[Context] = Context,
        max_body_size: int | None = DEFAULT_MAX_BODY_SIZE,
        allowed_hosts: Sequence[str] | None = None,
        redirect_slashes: bool | Literal[307, 308] = False,
    ) -> None:
        self._error_handler = error_handler or default_error_handler(debug=debug)
        self._exception_handlers: dict[type[Exception], ErrorHandler] = {}
        self._context_class = context_class
        self._max_body_size = max_body_size
        self._allowed_hosts = (
            None if allowed_hosts is None else HostPolicy(allowed_hosts)
        )
        self._redirect_slashes = _resolve_redirect_slashes(redirect_slashes)
        self._registry = _Registry(debug=debug)
        self._middleware: list[Middleware] = []
        self._startup: list[Hook] = []
        self._shutdown: list[Hook] = []
        self._lifespans: list[LifespanContext] = []
        self._open_contexts: AsyncExitStack | None = None
        self._http: _ScopeHandler | None = None
        self._ws: _ScopeHandler | None = None
        self._not_allowed: dict[str, Handler] = {}

    # --- registration ---------------------------------------------------

    def route(
        self,
        method: str,
        path: str,
        handler: Handler,
        *,
        middleware: Sequence[Middleware] = (),
    ) -> None:
        self._registry.register(
            _RouteSpec(method, path, handler, _route_middleware(middleware))
        )

    def websocket(self, path: str, handler: WebSocketHandler) -> None:
        self._registry.register(_RouteSpec("WEBSOCKET", path, handler, ()))

    def mount_asgi(self, prefix: str, app: ASGIApp) -> None:
        """Mount a standard ASGI 3.0 sub-application under ``prefix``.

        Matches both HTTP and WebSocket scopes at ``prefix`` and beneath it,
        rewriting ``root_path``, ``path``, and ``raw_path`` per ASGI 3.0.
        Specific Lettia routes (static and parameterized) take precedence over
        mounted sub-applications, while mounted sub-applications outrank
        wildcard ``/*`` routes. Mounted sub-applications bypass Lettia HTTP
        middleware and manage their own lifespan (use ``app.lifespan(...)`` if
        the sub-application needs startup/shutdown).
        """
        if not callable(app):
            raise TypeError(f"mount_asgi expects an ASGI callable, got {app!r}")
        self._registry.register_mount(MountSpec(prefix, app))

    def group(self, prefix: str, *middleware: Middleware) -> Group:
        self._registry.ensure_open()
        return self._group_class(self._registry, _check_prefix(prefix), middleware)

    @property
    def prefix(self) -> str:
        return ""

    @property
    def debug(self) -> bool:
        return self._registry.debug

    @property
    def state(self) -> dict[str, object]:
        """Storage for extensions built on top of Core, shared with all groups."""
        return self._registry.state

    def add_startup_problem(self, message: str) -> None:
        """Record a problem that makes startup fail; ``build`` lists them all."""
        self._registry.add_problem(message)

    def add_startup_check(self, check: StartupCheck) -> None:
        """Run ``check`` when the app is built; it returns the problems it finds."""
        self._registry.add_check(check)

    def use(self, *middleware: Middleware) -> None:
        """Add global middleware; the first one given is the outermost."""
        self._registry.ensure_open()
        self._middleware.extend(middleware)

    def add_exception_handler[E: Exception](
        self,
        exc_type: type[E],
        handler: Callable[[Context, E], Awaitable[Response]],
    ) -> None:
        """Answer exceptions of ``exc_type`` (and its subclasses) with ``handler``.

        The most specific registered class wins; an exception no handler claims
        goes to ``error_handler`` (or the default one). A claimed exception is
        not logged by Core: log it in the handler if you want it recorded.
        ``ClientDisconnect`` is never converted, so it cannot be registered.
        """
        self._registry.ensure_open()
        if not (isinstance(exc_type, type) and issubclass(exc_type, Exception)):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"exc_type must be an Exception class, got {exc_type!r}")
        if issubclass(exc_type, ClientDisconnect):
            raise ValueError("ClientDisconnect is not converted to a response")
        if exc_type in self._exception_handlers:
            raise ValueError(
                f"a handler for {exc_type.__qualname__} is already registered"
            )
        self._exception_handlers[exc_type] = cast(ErrorHandler, handler)

    def on_startup(self, hook: Hook) -> None:
        self._registry.ensure_open()
        self._startup.append(hook)

    def on_shutdown(self, hook: Hook) -> None:
        self._registry.ensure_open()
        self._shutdown.append(hook)

    def lifespan(self, context: LifespanContext) -> None:
        """Hold a resource for the life of the app, as an async context manager.

        Contexts are entered in order before the startup hooks and left in
        reverse after the shutdown hooks. When startup fails, only the contexts
        that were already entered are left, so a resource that opened is always
        closed. ``context`` is called with no arguments, for example a function
        decorated with ``contextlib.asynccontextmanager``.
        """
        self._registry.ensure_open()
        self._lifespans.append(context)

    # --- assembly -------------------------------------------------------

    def build(self) -> None:
        """Run the startup checks and assemble every chain; idempotent."""
        self._built_http()

    def _built_http(self) -> _ScopeHandler:
        if self._http is None:
            self._http, self._ws = self._assemble()
            self._registry.built = True
        return self._http

    def _built_ws(self) -> _ScopeHandler:
        if self._ws is None:
            self._http, self._ws = self._assemble()
            self._registry.built = True
        return self._ws

    def _assemble(self) -> tuple[_ScopeHandler, _ScopeHandler]:
        problems = list(self._registry.problems)
        for check in self._registry.checks:
            problems.extend(check())
        router = Router()
        for spec in self._registry.routes:
            handler: Handler | WebSocketHandler = (
                spec.handler
                if spec.method == "WEBSOCKET"
                else self._chain(spec.middleware, cast(Handler, spec.handler))
            )
            try:
                router.add(spec.method, spec.path, handler)
            except ValueError as exc:
                problems.append(str(exc))
        mounts, mount_problems = compile_mounts(self._registry.mounts)
        problems.extend(mount_problems)
        if problems:
            raise StartupError(problems)
        if self._redirect_slashes is None:
            not_found = self._chain((), _raise_not_found)
        else:
            redirect_status = self._redirect_slashes

            async def _not_found_or_redirect(c: Context) -> Response:
                location = _trailing_slash_location(c.request, router)
                if location is not None:
                    return c.redirect(location, status=redirect_status)
                raise HTTPError(404, "Not Found")

            not_found = self._chain((), _not_found_or_redirect)

        async def dispatch(c: Context) -> Response:
            request = c.request
            raw_path = request.raw_path
            if request.root_path:
                raw_path = strip_raw_prefix(raw_path, encode_prefix(request.root_path))
            result = router.match(request.method, raw_path)
            try:
                if isinstance(result, Matched):
                    c.path_params = result.path_params
                    return await cast(Handler, result.handler)(c)
                if isinstance(result, MethodNotAllowed):
                    return await self._method_not_allowed(result.allow_header)(c)
                return await not_found(c)
            except ClientDisconnect:
                raise
            except Exception as exc:  # defensive: every layer already converts
                return await self._to_response(c, exc)

        base_http = asgi_app(
            dispatch,
            max_body_size=self._max_body_size,
            context_class=self._context_class,
            allowed_hosts=self._allowed_hosts,
        )
        base_ws = _websocket_app(router)
        if not mounts:
            return base_http, base_ws
        return (
            _mounted_http(router, mounts, base_http),
            _mounted_ws(router, mounts, base_ws),
        )

    def _chain(
        self, group_middleware: Sequence[Middleware], handler: Handler
    ) -> Handler:
        # Convert errors around the handler and around every middleware, so a
        # middleware that raises (an auth check, say) still yields a response
        # that the middleware outside it can decorate and log.
        chain = self._convert_errors(handler)
        for wrap in reversed([*self._middleware, *group_middleware]):
            chain = self._convert_errors(wrap(chain))
        return chain

    def _convert_errors(self, handler: Handler) -> Handler:
        """Turn exceptions into responses so middleware only ever sees responses."""

        async def run(c: Context) -> Response:
            try:
                return await handler(c)
            except ClientDisconnect:
                raise
            except Exception as exc:
                return await self._to_response(c, exc)

        return run

    def _handler_for(self, exc: Exception) -> ErrorHandler | None:
        """The registered handler for the most specific class of ``exc``."""
        if self._exception_handlers:
            for cls in type(exc).__mro__:
                found = self._exception_handlers.get(cls)
                if found is not None:
                    return found
        return None

    async def _to_response(self, c: Context, exc: Exception) -> Response:
        handler = self._handler_for(exc)
        if handler is None:
            handler = self._error_handler
            if not isinstance(exc, HTTPError):
                logger.error(
                    "unhandled exception on %s %s",
                    c.request.method,
                    c.request.loggable_path,
                    exc_info=exc,
                )
        try:
            return await handler(c, exc)
        except Exception:
            logger.exception("the error handler failed")
            return problem_response(500, "Internal Server Error")

    def _method_not_allowed(self, allow: str) -> Handler:
        chain = self._not_allowed.get(allow)
        if chain is None:
            chain = self._chain((), _raise_method_not_allowed(allow))
            self._not_allowed[allow] = chain
        return chain

    # --- ASGI -----------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "http":
            http = self._http or self._built_http()
            try:
                await http(scope, receive, send)
            except ClientDisconnect:
                return  # nobody is left to answer
        elif kind == "websocket":
            ws_app = self._ws or self._built_ws()
            await ws_app(scope, receive, send)
        elif kind == "lifespan":
            await run_lifespan(receive, send, start=self._start, stop=self._stop)
        else:
            raise NotImplementedError(f"unsupported ASGI scope: {kind}")

    async def _start(self) -> str | None:
        """Run the startup checks, the contexts, then the hooks.

        Returns a failure message, after leaving every context that was entered.
        """
        contexts = AsyncExitStack()
        try:
            self.build()
            for context in self._lifespans:
                await contexts.enter_async_context(context())
            for hook in self._startup:
                await hook()
        except Exception as exc:
            await _close_after_failed_startup(contexts)
            if isinstance(exc, StartupError):
                return str(exc)
            return f"{type(exc).__name__}: {exc}"
        except BaseException:
            # Cancelled while starting (the server is shutting down): there is
            # nobody to report to, but what was opened must still be closed.
            await _close_after_failed_startup(contexts)
            raise
        self._open_contexts = contexts
        return None

    async def _stop(self) -> str | None:
        """Run every shutdown hook, last registered first, even after a failure."""
        failures: list[str] = []
        for hook in reversed(self._shutdown):
            try:
                await hook()
            except Exception as exc:
                failures.append(f"{type(exc).__name__}: {exc}")
        contexts, self._open_contexts = self._open_contexts, None
        if contexts is not None:
            try:
                await contexts.aclose()  # every context is left, even if one fails
            except Exception as exc:
                failures.append(f"{type(exc).__name__}: {exc}")
        return "; ".join(failures) if failures else None


async def _close_after_failed_startup(contexts: AsyncExitStack) -> None:
    try:
        await contexts.aclose()
    except Exception:
        # The startup failure is what gets reported; this one is only logged.
        logger.exception("a lifespan context failed while closing after startup failed")


async def _raise_not_found(c: Context) -> Response:
    raise HTTPError(404, "Not Found")


def _raise_method_not_allowed(allow: str) -> Handler:
    async def handler(c: Context) -> Response:
        raise HTTPError(405, "Method Not Allowed", headers={"allow": allow})

    return handler


def _route_raw_path(scope: Scope) -> bytes:
    raw_path = scope.get("raw_path")
    raw = raw_path_from(scope["path"]) if not raw_path else cast(bytes, raw_path)
    root_path = str(scope.get("root_path", "")).rstrip("/")
    if not root_path:
        return raw
    return strip_raw_prefix(raw, encode_prefix(root_path))


def _mounted_http(
    router: Router,
    mounts: tuple[MountedASGI, ...],
    base_http: _ScopeHandler,
) -> _ScopeHandler:
    async def http_app(scope: Scope, receive: Receive, send: Send) -> None:
        raw_path = _route_raw_path(scope)
        if router.match(scope["method"], raw_path, allow_wildcard=False) is None:
            mount = match_mount(mounts, raw_path)
            if mount is not None:
                child_scope = rewrite_mount_scope(scope, mount, raw_path)
                await mount.app(child_scope, receive, send)
                return
        await base_http(scope, receive, send)

    return http_app


def _mounted_ws(
    router: Router,
    mounts: tuple[MountedASGI, ...],
    base_ws: _ScopeHandler,
) -> _ScopeHandler:
    async def ws_app(scope: Scope, receive: Receive, send: Send) -> None:
        raw_path = _route_raw_path(scope)
        if router.match("WEBSOCKET", raw_path, allow_wildcard=False) is None:
            mount = match_mount(mounts, raw_path)
            if mount is not None:
                child_scope = rewrite_mount_scope(scope, mount, raw_path)
                await mount.app(child_scope, receive, send)
                return
        await base_ws(scope, receive, send)

    return ws_app


def _can_deny(scope: Scope) -> bool:
    return "websocket.http.response" in scope.get("extensions", {})


def _websocket_app(router: Router) -> _ScopeHandler:
    async def websocket_app(scope: Scope, receive: Receive, send: Send) -> None:
        raw_path = _route_raw_path(scope)
        result = router.match("WEBSOCKET", raw_path)
        if isinstance(result, Matched):
            await _serve_websocket(
                cast(WebSocketHandler, result.handler),
                result.path_params,
                scope,
                receive,
                send,
            )
        elif isinstance(result, MethodNotAllowed):
            await _refuse_websocket(
                scope,
                receive,
                send,
                405,
                "Method Not Allowed",
                [(b"allow", result.allow_header.encode("latin-1"))],
            )
        else:
            await _refuse_websocket(scope, receive, send, 404, "Not Found")

    return websocket_app


async def _serve_websocket(
    handler: WebSocketHandler,
    path_params: dict[str, str],
    scope: Scope,
    receive: Receive,
    send: Send,
) -> None:
    ws = WebSocket(scope, receive, send, path_params=path_params)
    try:
        await handler(ws)
    except WebSocketDisconnect:
        return
    except Exception as exc:
        logger.exception(
            "unhandled exception in WebSocket handler on %s",
            scope.get("path"),
            exc_info=exc,
        )
        if ws.application_state == WebSocketState.CONNECTED:
            await ws.close(code=1011, reason="Internal Server Error")
        elif ws.application_state == WebSocketState.CONNECTING:
            if _can_deny(scope):
                await _send_websocket_denial(
                    receive, send, 500, "Internal Server Error"
                )
            else:
                await ws.close(code=1011, reason="Internal Server Error")


async def _refuse_websocket(
    scope: Scope,
    receive: Receive,
    send: Send,
    status: int,
    title: str,
    headers: Sequence[tuple[bytes, bytes]] = (),
) -> None:
    if _can_deny(scope):
        await _send_websocket_denial(receive, send, status, title, headers)
    else:
        await _send_websocket_close(receive, send, 4000 + status, title)


async def _send_websocket_close(
    receive: Receive, send: Send, code: int, reason: str = ""
) -> None:
    message = await receive()
    if message.get("type") == "websocket.connect":
        await send({"type": "websocket.close", "code": code, "reason": reason})


async def _send_websocket_denial(
    receive: Receive,
    send: Send,
    status: int,
    title: str,
    headers: Sequence[tuple[bytes, bytes]] = (),
) -> None:
    message = await receive()
    if message.get("type") == "websocket.connect":
        body = problem_response(status, title).body
        body_bytes = body if isinstance(body, bytes) else b""
        all_headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body_bytes)).encode("ascii")),
            *headers,
        ]
        await send(
            {
                "type": "websocket.http.response.start",
                "status": status,
                "headers": all_headers,
            }
        )
        await send(
            {
                "type": "websocket.http.response.body",
                "body": body_bytes,
                "more_body": False,
            }
        )
