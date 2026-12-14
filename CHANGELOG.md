# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.8.0] - 2026-12-14

### Added
- Automated global architecture invariants in `tests/architecture/`: `GLOBAL-03` (verifying `pyproject.toml` and fresh-interpreter imports of `lettia`, `core`, `middleware`, and `contract` depend strictly on `msgspec` only) and `GLOBAL-04` (AST check restricting `get_type_hints` to registration/mount modules).
- Closed all remaining 38 module-level `GAP` items across `core`, `middleware`, `contract`, `cli`, `testing`, and `extensions`, bringing `spec/verification.md` to **0 `GAP` items** across all 357 behavioral checks.
- Production deployment and ASGI interoperability guide (`docs/deployment.md`, linked from `docs/index.md`) covering OpenTelemetry, Prometheus, Sentry, Nginx/Caddy/Traefik reverse proxies, and bidirectional Starlette/Lettia coexistence, backed by integration tests (`tests/integration/test_ecosystem_interop.py`).

### Changed
- Bumped version to `0.8.0`.

## [0.7.0] - 2026-12-14

### Added
- `lettia.core.transform_body(response, transform)` and `BodyTransform`: composable helper for transforming `bytes` and `AsyncIterator[bytes]` response bodies in middleware. Guarantees `aclose()` on both the transformed and underlying iterators across normal completion, early break, mid-stream errors, `HEAD` requests without iteration, and client disconnects (`watch_disconnect=True`), while preserving `after_send`, stripping stale `content-length` headers, and leaving bodiless responses (`None`, `1xx`, `204`, `304`) untouched.
- `App(..., redirect_slashes: bool | Literal[307, 308] = False)` on both `lettia.core.App` and `lettia.App`: opt-in trailing-slash redirect (disabled by default with zero fast-path overhead). When enabled, redirects only on 404 when a non-wildcard counterpart route (`/x` <-> `/x/`) matches the same HTTP method, using `307` (default for `True`) or `308`, preserving `root_path`, percent-encoding, and query strings through app middleware, blocking open-redirect/CRLF payloads, and leaving wildcards, `StaticFiles`, and `mount_asgi` untouched.

### Changed
- Bumped version to `0.7.0`.

## [0.6.0] - 2026-12-14

### Added
- `TestClient` arbitrary `ASGIApp` support: `TestClient`, `_Lifespan`, and `WebSocketTestSession` now accept any ASGI 3.0 application (including `App` wrapped in third-party ASGI middleware such as Starlette's `GZipMiddleware`), plus `lifespan: bool = True` and `root_path: str = ""` options. Unwrapped Lettia `App` instances still call `build()` on entry so `StartupError.problems` stays intact, while wrapped apps surface startup problems via lifespan startup.
- `App.mount_asgi(prefix, app)` and `Group.mount_asgi(prefix, app)`: mounts standard ASGI 3.0 HTTP and WebSocket sub-applications (with optional `"/"` root fallback), rewriting `root_path`, `path`, and `raw_path` per ASGI 3.0. Specific Lettia routes (static and parameterized) take precedence over mounted sub-applications, mounted sub-applications outrank wildcard `/*` routes, and invalid or duplicate prefixes are reported as `StartupError` problems at `app.build()`.
- `lettia.core.from_asgi_middleware(factory, *args, **kwargs)`: adapts standard ASGI 3.0 middleware classes and factories into Lettia `Middleware` for `app.use()`, `Group`, and contract `mount(middleware=...)`, preserving request bodies, multi-valued headers, non-buffered streaming (including `EventStream` with `watch_disconnect=True`), `after_send`, `ClientDisconnect`, and per-layer error conversion.
- ASGI `root_path` support: `RequestHead.root_path`, `WebSocket.root_path`, `make_context(..., root_path=...)`, automatic `root_path` prefix handling during routing across both server-prefixed (uvicorn) and unprefixed (hypercorn/httpx) scopes, and subpath-aware `openapi_url`, local `assets`, and same-origin `favicon` resolution in `lettia.extensions.docs` (Scalar, Swagger UI, Redoc; CDN and offline modes).
- Multi-server WebSocket integration tests (`uvicorn`, `hypercorn`, `granian`) and full edge-case test coverage closing `CONTRACT-CONTEXT-03`, `MIDDLEWARE-CROSSORIGIN-13`, `MIDDLEWARE-REQUESTID-07`, and `TESTING-CLIENT-08/09/10` in `spec/verification.md`.

### Changed
- Widened `lettia.core.ASGIApp` to accept `MutableMapping[str, Any]` scopes (while keeping `Scope = Mapping[str, Any]` for `App.__call__` and `WebSocket.scope`), matching ASGI 3.0, `httpx.ASGITransport`, and Starlette typing without casts.
- Bumped version to `0.6.0`.

## [0.5.5] - 2026-11-06

### Added
- `app.add_exception_handler(exc_type, handler)`: answers exceptions of `exc_type` and its subclasses with `handler`, an `async (Context, exc) -> Response` whose `exc` can be annotated with `exc_type`. The most specific registered class wins, and an exception no handler claims still goes to `error_handler=` or the default handler, so one custom mapping no longer means rewriting the handling of `HTTPError`. Registering the same class twice, a class that is not an `Exception`, or `ClientDisconnect` is an error, and so is registering after the app was built.

### Changed
- An exception that a registered handler claims is no longer logged as `unhandled exception`, with a traceback; log it in the handler if you want a record. Apps that register no handler see no change, and exceptions nobody claims are logged as before.
- Bumped version to `0.5.5`.

## [0.5.4] - 2026-11-06

### Added
- `scheme`, `host`, `base_url` and `url` on `RequestHead` (so on `c.request` and on a guard's head). `scheme` comes from the ASGI scope; `host` is the `Host` header in lower case with its port, falling back to the address the server listens on when the header is missing or malformed (`localhost` for a Unix socket); `url` keeps the raw path and the query string as received. `root_path` is not part of them.
- `App(allowed_hosts=[...])`: exact names, `*.example.com` and `*`. When set, reading `host`, `base_url` or `url` for a host that is not allowed raises `HTTPError(400)`. It is off by default; the `Host` header is chosen by the client, so check it before using it in links people will follow. WebSocket guards get the values without the check.
- `make_context(..., scheme="http")` for testing handlers that read the URL.
- Documentation of how to run behind a proxy: Lettia never reads `Forwarded` or `X-Forwarded-*`; configure the server (uvicorn `--forwarded-allow-ips`, hypercorn `ProxyFixMiddleware`) so that it rewrites the scope.

### Changed
- Bumped version to `0.5.4`.

## [0.5.3] - 2026-11-06

### Added
- `SessionMiddleware.read(head)`: the session data a request carries, as a read-only mapping, for use in a contract guard (a guard sees only the `RequestHead`, so it cannot use `Session.of(c)`). It reads the cookie exactly as the middleware does, with the same keys, name, lifetime and size limit, and writes nothing. The mapping is empty for a missing, forged, expired or repeated cookie; flash messages are not part of it.
- `ApiKeyCookie(name)`, a security scheme for a guard that reads a cookie; OpenAPI describes it as `{"type": "apiKey", "in": "cookie", "name": name}`.

### Changed
- Bumped version to `0.5.3`.

## [0.5.2] - 2026-11-06

### Added
- Contract response classes `Accepted[T]` (202), `BadRequest[T]` (400), `Conflict[T]` (409) and the redirects `MovedPermanently` (301), `Found` (302), `SeeOther` (303), `TemporaryRedirect` (307) and `PermanentRedirect` (308). A redirect takes its `location` as the required `Location` header and has no body; OpenAPI lists the status, its reason and the header.
- `Context.redirect(location, status=302)` for Core handlers; a status other than 301, 302, 303, 307 or 308, an empty location or one with a line break is a `ValueError`.
- `Response.set_cookie(...)` and `Response.delete_cookie(...)`: `HttpOnly` and `SameSite=Lax` by default, several cookies side by side, validation of name, value, path and domain against header injection, the `__Secure-` and `__Host-` rules, and a refusal of cookies browsers would drop (over 4096 bytes).
- `Container.wire(app, services, *, middleware=None)` forwards the `mount(middleware=...)` mapping to the service that implements each contract method; an entry no wired service implements is a startup problem.
- Documentation for putting compression, host checks and HTTPS redirects in front of the app as ASGI middleware, including keeping server-sent events out of compression.

### Changed
- `lettia.extensions.sessions` writes its cookie with the new Core serializer instead of `http.cookies`; the cookie has the same meaning, with the attributes in a fixed order, and a cookie over 4096 bytes is refused with a `ValueError` from the serializer.
- Bumped version to `0.5.2`.

## [0.5.1] - 2026-11-06

### Added
- `middleware=` on `route`, `get`, `post`, `put`, `patch`, `delete` and `options` (on `App` and `Group`): a sequence of middleware that wraps one route, inside the group middleware, with error conversion at every boundary like any other middleware. A single callable instead of a sequence raises `TypeError`.
- `mount(implementation, *, codec=None, middleware=None)`: `middleware` maps contract methods (for example `Api.login`) to the middleware that wraps only that operation, outside its guard. A key that is not an operation of a mounted contract, or one for a WebSocket operation, is a startup problem. The contract itself is unchanged.

### Changed
- Bumped version to `0.5.1`.

## [0.5.0] - 2026-11-06

The planned 0.4.1, 0.4.2 and 0.4.3 milestones were built and verified together and ship as this release; the extensions below are no longer marked experimental.

### Added
- `lettia.extensions.docs`: `mount_docs(app, prefix="/docs", provider="scalar", *, title=None, favicon=None, theme="auto", assets=None)` for Scalar, Swagger UI and the new Redoc, with light/dark/auto themes, a favicon, and an offline mode that serves the pinned bundles from a directory (hash-checked at startup, strict CSP on the page). `App(docs_url=..., docs_ui=...)` now delegates to it and accepts `docs_ui="redoc"`; `App.title` and `App.openapi_url` are public read-only properties.
- `lettia.extensions.sse`: `ServerSentEvent`, `EventStream[T]` (a contract response class) and `event_stream(...)` for core routes. JSON `data`, validated `event`/`id`/`retry`, `: connected` first comment, `: keep-alive` heartbeats that never cancel the producer, `Cache-Control: no-cache` and `X-Accel-Buffering: no`.
- `lettia.contract.StreamReply[T]`: the generic hook for a response whose body is an `AsyncIterator[T]` (compiled at mount time, reflected in OpenAPI as a `text/event-stream` string schema plus `x-lettia-item-schema`).
- `Response(watch_disconnect=True)`: the ASGI adapter watches `receive` while a body streams, cancels the stream and closes the source when the client disconnects, and then skips `after_send`. Off by default; other responses take the old path.
- `lettia.extensions.sessions`: `SessionMiddleware` and `Session.of(c)`, a cookie signed with HMAC-SHA256 (readable, not encrypted) with flash messages, key rotation, server-checked expiry and strict parsing. No server-side storage, so no revocation.
- `lettia.extensions.ratelimit`: `rate_limit("5/minute")` middleware with an in-memory sliding window per client IP (or a custom `key=`), `429` problem responses with `Retry-After`, `X-RateLimit-*` headers and a bounded number of identities (`503` rather than eviction when full). One process only.
- Guides: `docs/sessions.md`, `docs/ratelimit.md`; sections for the new extensions in `docs/extensions.md`, `docs/contract.md`, `docs/core.md` and `docs/openapi.md`.

### Changed
- Swagger UI is pinned to 5.34.1 (native dark mode); Scalar stays at 1.60.0; Redoc is pinned to 2.5.4. All CDN files carry SRI hashes.
- `lettia.docs` moved to `lettia.extensions.docs.pages`; the old module is gone.
- Bumped version to `0.5.0`.

## [0.4.0] - 2026-11-05

### Added
- `Response(after_send=...)`: a synchronous callback the ASGI adapter calls once, after the whole response was sent and a streamed body was closed. It is not called when the handler, the send or the stream fails or the request is cancelled.
- Documentation: WebSocket `Origin` checking (`docs/websocket.md#security`), sending a declared `Problem` reply as `application/problem+json`, the limits of group middleware (404/405 and WebSocket routes are not covered), and the lifetime of request-scoped resources in background tasks.

### Changed
- Background tasks now start after the response was sent successfully instead of as soon as the handler returns. They no longer start when the send fails, a streamed body fails or the request is cancelled, nor when an outer middleware replaces the response. Tasks queued before a handler error still run once the resulting 500 was sent.
- A background task can no longer resolve `Injected` attributes even when `DIMiddleware` is the outer middleware; it raises `RuntimeError` like with the other order. The request scope is closed before any task runs, so tasks must open the resources they need.
- Bumped version to `0.4.0`.

### Fixed
- The startup problem for a wrong WebSocket operation signature now says `(self, c, ws)` instead of `(self, c, req)`.
- `StaticFiles.mount(app, "/", directory)` no longer raises `ValueError`; it registers `GET /*` and `GET /`.
- `StaticFiles` handles `If-None-Match` lists, weak tags and `*`, and ignores `If-Modified-Since` when `If-None-Match` is present (RFC 9110 section 13.1.3).
- Background tasks given a sync callable that returns an awaitable (lambda, `functools.partial`, object with `async def __call__`) now await it instead of dropping the coroutine.
- An invalid response header name (`HeaderName("Bad Name")`) is reported as a startup problem instead of raising `ValueError` from `mount()`.
- A response or request body type with no JSON Schema (for example `dict[str, object]`) is reported as a startup problem (`OpenAPI schemas: cannot generate a JSON schema`) instead of an unhandled `TypeError`.
- `Container.wire()` now binds `Injected` declarations inherited from base classes, written as strings (`from __future__ import annotations`), or declared as `ClassVar[Injected[T]]`, which is the form to use on `@dataclass` services.
- `Container.wire()` reports a scoped constructor dependency (directly or through a transient) as a startup problem and does not mount the service, instead of silently sharing one scoped instance, never torn down, across all requests. The check stops before the scoped factory runs. Declare such dependencies as `Injected[T]`.
- `Container.wire()` raises a clear `TypeError` for a bare `Injected` / `ClassVar[Injected]` annotation and for an unresolvable `Injected[...]` string annotation (including through an import alias); a bare `Injected` annotation no longer makes the descriptor try to resolve `Injected` itself.

## [0.3.1] - 2026-10-18

### Added
- **Core WebSocket Support**:
  - Full ASGI 3.0 bidirectional WebSocket implementation (`WebSocket`, `WebSocketDisconnect`, `WebSocketError`).
  - Pre-handshake authentication guards on WebSocket routes (`@op.websocket("/ws", guard=...)`).
  - Native Radix router integration supporting full static, parameter, and wildcard routes for WebSockets.
- **Dependency Injection Extension (`lettia.extensions.di`)**:
  - Declarative dependency injection via `Injected[T]` descriptor backed by `rodi`.
  - Zero-overhead handler signatures: preserves explicit `(self, c, req)` signatures without per-request reflection.
  - Automated request-scoped async teardown (`aclose` / `close`).
  - Decoupled `__injected__` protocol hook for third-party extensions.
- **Background Tasks Extension (`lettia.extensions.tasks`)**:
  - Lightweight in-process background task queue (`BackgroundTasks`, `BackgroundTask`, `BackgroundTasksMiddleware`).
  - Non-blocking sequential FIFO execution dispatched after HTTP response delivery.
  - Integration with ASGI Lifespan shutdown draining (`middleware.drain(timeout_sec=...)`).
  - Dual ergonomics via `BackgroundTasks.of(c)` and declarative `Injected[BackgroundTasks]`.
- **Static Files Serving Extension (`lettia.extensions.staticfiles`)**:
  - High-security static file server (`StaticFiles`) with CWE-22 Path Traversal and dotfile defenses.
  - RFC 7232 conditional caching (`ETag`, `If-None-Match`, `Last-Modified`, `If-Modified-Since`, `304 Not Modified`).
  - RFC 7233 single-part byte-range parsing and partial content streaming (`HTTP 206 Partial Content`, `416 Range Not Satisfiable`).
  - Non-blocking 64KB async chunk streaming via `asyncio.to_thread`.
  - SPA (Single Page Application) HTML5 fallback support (`html=True`).
  - One-liner mount helper: `StaticFiles.mount(app, prefix, directory)`.
- **API Docs UI**:
  - `App(docs_url="/docs", docs_ui="scalar" | "swagger")` serves an interactive OpenAPI viewer loaded from a version-pinned CDN file with a Subresource Integrity hash.

### Changed
- Bumped version to `0.3.1`.
