# Deployment and ASGI interoperability

Lettia keeps its runtime dependencies strictly at `msgspec`. Production concerns
such as distributed tracing, metrics scraping, error reporting, TLS termination,
and incremental migration are composed with standard ASGI 3.0 servers, proxies,
and middleware.

## Observability

### OpenTelemetry

Wrap the assembled `App` with `OpenTelemetryMiddleware` from
`opentelemetry-instrumentation-asgi` so every HTTP and WebSocket request is
traced from the outermost ASGI boundary (lifespan passes straight through):

```python
from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

from myapi import app

application = OpenTelemetryMiddleware(app)
```

Serve `application` with `uvicorn myapi:application`. Because `TestClient`
accepts any `ASGIApp`, you can test `application` directly in integration tests.

### Prometheus metrics

Mount a standard Prometheus ASGI metrics app (for example
`prometheus_client.make_asgi_app()`) on a dedicated prefix with `mount_asgi`:

```python
from prometheus_client import make_asgi_app

app.mount_asgi("/metrics", make_asgi_app())
```

Expose `/metrics` only on an internal interface or restrict access at your
reverse proxy. If you also want per-request counters or histograms, wrap `app`
with an ASGI metrics middleware or add a Lettia middleware via `app.use(...)`.

### Sentry

Wrap `app` with `SentryAsgiMiddleware` (or initialize `sentry_sdk` with its ASGI
integration) outside `App`:

```python
import sentry_sdk
from sentry_sdk.integrations.asgi import SentryAsgiMiddleware

sentry_sdk.init(dsn="...")
application = SentryAsgiMiddleware(app)
```

Combine this with Lettia's built-in `request_id()` and `access_log()` middleware
so log lines and Sentry events share the same correlation ID.

## Reverse proxies and TLS

Lettia never reads `Forwarded` or `X-Forwarded-*` headers directly. Configure
the ASGI server to trust only your proxy, and set `allowed_hosts` on `App`
whenever handlers read `request.host`, `request.base_url`, or `request.url`:

```python
app = App(
    title="Orders API",
    docs_url="/docs",
    allowed_hosts=["api.example.com"],
)
```

### ASGI servers behind a proxy

| Server | Command (subpath `/api`, trusting proxy) |
| --- | --- |
| Uvicorn | `uvicorn myapi:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips="10.0.0.1" --root-path /api` |
| Hypercorn | `hypercorn myapi:application --bind 127.0.0.1:8000 --root-path /api` (wrap `app` with `hypercorn.middleware.ProxyFixMiddleware` when trusting forwarded headers) |
| Granian | `granian --interface asgi --host 127.0.0.1 --port 8000 --url-path-prefix /api myapi:app` |

With `--root-path /api`, Lettia routes both server-prefixed scopes (Uvicorn) and
unprefixed scopes (Hypercorn), exposes `request.root_path == "/api"`, and
automatically prefixes `openapi_url`, local `assets`, and same-origin `favicon`
links in `lettia.extensions.docs`.

### Nginx

```nginx
location /api/ {
    proxy_pass http://127.0.0.1:8000/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    # Required for WebSocket upgrades:
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";

    # Required for Server-Sent Events (disable proxy buffering):
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

### Caddy

```caddyfile
api.example.com {
    handle_path /api/* {
        reverse_proxy 127.0.0.1:8000 {
            flush_interval -1
        }
    }
}
```

`flush_interval -1` streams Server-Sent Events without buffering, and Caddy
handles WebSocket upgrades and `X-Forwarded-*` headers automatically.

### Traefik

Configure a `StripPrefix` middleware for `/api` alongside `--root-path /api` on
the ASGI server, and keep response compression disabled for `text/event-stream`
routes so SSE frames are delivered immediately.

## Coexistence and incremental migration

### Hosting another ASGI app inside Lettia

Use `mount_asgi` to keep legacy Starlette/FastAPI routes, GraphQL endpoints, or
admin panels running beside new Lettia contracts:

```python
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from lettia import App

app = App(title="Modern API")
app.mount_asgi("/legacy", legacy_starlette_app)
app.mount_asgi("/", fallback_asgi_app)  # optional catch-all fallback
```

Specific Lettia routes (static and parameterized) take precedence over mounted
sub-applications, so you can migrate one endpoint at a time from `/legacy/...`
into a Lettia contract without changing client URLs. If a mounted sub-app needs
lifespan startup/shutdown, manage its resources explicitly via `app.lifespan(...)`:

```python
@asynccontextmanager
async def legacy_resources() -> AsyncIterator[None]:
    async with legacy_starlette_app.router.lifespan_context(legacy_starlette_app):
        yield

app.lifespan(legacy_resources)
```

### Hosting Lettia inside an existing ASGI application

Because `lettia.App` is a standard ASGI 3.0 callable with `root_path` support,
you can mount it inside an existing Starlette (or other ASGI) host application:

```python
from starlette.applications import Starlette
from starlette.routing import Mount

from myapi import lettia_app

host_app = Starlette(
    routes=[
        Mount("/v2", app=lettia_app),
    ],
)
```

Requests to `/v2/...`, `/v2/openapi.json`, and `/v2/docs` receive
`root_path="/v2"` and resolve links under `/v2` automatically.

## See also

- [core.md](core.md) — `mount_asgi`, `from_asgi_middleware`, `allowed_hosts`, `root_path`, and lifecycle
- [openapi.md](openapi.md) — `mount_docs`, offline assets, and subpath deployment
- [websocket.md](websocket.md) — WebSocket origin checking and server behavior
- [extensions.md](extensions.md) — SSE, static files, sessions, and rate limiting
