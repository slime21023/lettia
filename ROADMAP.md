# Roadmap to 1.0

This document tracks the planned work from Lettia `0.5.5` (Alpha) to `1.0.0` (Production/Stable) for maintainers and adopters evaluating production readiness. It focuses on ASGI 3.0 ecosystem interoperability, closing verification gaps, and locking public API stability. Items that remain permanently out of scope (code generation, OpenAPI 3.0, Pydantic, sync handlers, Trio/AnyIO, and external-storage features) stay documented in [README.md](README.md#status-and-scope).

## Guiding constraints

Every milestone preserves Lettia's core design invariants:

- **Single runtime dependency:** `lettia.core` and `lettia.contract` depend only on `msgspec`. Optional tooling (`httpx`, `pyyaml`, `rodi`, and third-party ASGI integrations) stays outside the core import path.
- **Strict one-way layering:** Lower layers never import higher ones, enforced by `tests/architecture/test_layers.py` and `tests/architecture/test_import_independence.py`.
- **Mount-time work only:** Annotation parsing, codec compilation, and guard composition happen once at registration or mount time, never per request.
- **Three-checker typing parity:** All public APIs remain verified under strict `pyrefly`, `pyright`, and `mypy`.

## Milestone overview

The following table summarizes the four release milestones leading to `1.0.0`:

| Milestone | Status | Goal | Tracked issues |
| --- | --- | --- | --- |
| [v0.6.0 - ASGI Ecosystem Interop](https://github.com/slime21023/lettia/milestone/1) | Completed (`2026-12-14`) | Interoperate cleanly with external ASGI middleware, sub-applications, and reverse-proxy `root_path` deployments. | [#1](https://github.com/slime21023/lettia/issues/1)–[#5](https://github.com/slime21023/lettia/issues/5) |
| [v0.7.0 - HTTP Streaming & Routing Polish](https://github.com/slime21023/lettia/milestone/2) | Completed (`2026-12-14`) | Provide safe streamed-body transformations and opt-in trailing-slash redirects without adding overhead to the fast path. | [#6](https://github.com/slime21023/lettia/issues/6)–[#7](https://github.com/slime21023/lettia/issues/7) |
| [v0.8.0 - Verification Zero-Gap & Ecosystem Recipes](https://github.com/slime21023/lettia/milestone/3) | Completed (`2026-12-14`) | Close all remaining `GAP` entries in `spec/verification.md` and publish verified observability and deployment recipes. | [#8](https://github.com/slime21023/lettia/issues/8)–[#11](https://github.com/slime21023/lettia/issues/11) |
| [v1.0.0 - Stable Release](https://github.com/slime21023/lettia/milestone/4) | Planned | Finalize the type-checker compatibility matrix, automate CI benchmark and release gates, freeze the public API, and graduate from Beta to `1.0.0`. | [#12](https://github.com/slime21023/lettia/issues/12)–[#14](https://github.com/slime21023/lettia/issues/14) |

## v0.6.0 — ASGI ecosystem interop (Completed)

This milestone removes the practical friction points when placing Lettia alongside existing ASGI 3.0 middleware, applications, and reverse proxies.

| Issue | Priority | Scope |
| --- | --- | --- |
| [#1](https://github.com/slime21023/lettia/issues/1) | P0 | Allow `TestClient` to accept any `ASGIApp`, including Lettia apps wrapped in third-party ASGI middleware (for example `GZipMiddleware` or `ProxyFixMiddleware`). |
| [#2](https://github.com/slime21023/lettia/issues/2) | P0 | Add `mount_asgi` on `App` and `Group` to mount HTTP and WebSocket ASGI 3.0 sub-applications with compliant `root_path`, `path`, and `raw_path` rewriting. |
| [#3](https://github.com/slime21023/lettia/issues/3) | P1 | Provide an adapter to run standard ASGI 3.0 middleware inside `app.use()`, `Group`, and contract `mount(middleware=...)` while preserving streaming and `after_send` semantics. |
| [#4](https://github.com/slime21023/lettia/issues/4) | P1 | Expose `root_path` on `RequestHead` and make `lettia.extensions.docs` resolve `openapi_url`, local assets, and same-origin favicons under subpath deployments. |
| [#5](https://github.com/slime21023/lettia/issues/5) | P2 | Complete WebSocket ASGI edge-case coverage in `WebSocketTestSession` and multi-server integration tests. |

## v0.7.0 — HTTP streaming and routing polish (Completed)

This milestone adds two targeted HTTP ergonomics features without altering Lettia's default strict matching or non-streaming performance.

| Issue | Priority | Scope |
| --- | --- | --- |
| [#6](https://github.com/slime21023/lettia/issues/6) | P1 | Add a composable helper for transforming streamed response bodies that preserves `aclose()`, `watch_disconnect`, and `after_send` guarantees. |
| [#7](https://github.com/slime21023/lettia/issues/7) | P2 | Add opt-in trailing-slash redirects (`307`/`308`) for matching counterpart routes, off by default and protected against open-redirect payloads. |

## v0.8.0 — Verification zero-gap and ecosystem recipes (Completed)

This milestone drove automated verification in [spec/verification.md](spec/verification.md) down to **0 `GAP` items** and added verified observability, reverse-proxy, and ASGI coexistence recipes (`docs/deployment.md`).

| Issue | Priority | Scope |
| --- | --- | --- |
| [#8](https://github.com/slime21023/lettia/issues/8) | P0 | Automate global invariants `GLOBAL-03` (runtime dependency isolation) and `GLOBAL-04` (`get_type_hints` restricted to registration/mount modules). |
| [#9](https://github.com/slime21023/lettia/issues/9) | P1 | Close all remaining `spec/verification.md` gaps in `core`, `middleware`, `contract`, and `cli`. |
| [#10](https://github.com/slime21023/lettia/issues/10) | P1 | Close all remaining `spec/verification.md` gaps in `extensions` and `testing`. |
| [#11](https://github.com/slime21023/lettia/issues/11) | P1 | Publish tested deployment and interoperability recipes for OpenTelemetry, Prometheus, Sentry, reverse proxies, and coexisting ASGI frameworks. |

## v0.9.0-beta to v1.0.0 — Stable release

This milestone establishes long-term release governance, freezes public APIs through a Beta soak period, and graduates Lettia to `1.0.0`.

| Issue | Priority | Scope |
| --- | --- | --- |
| [#12](https://github.com/slime21023/lettia/issues/12) | P2 | Track the upstream `pyrefly` entry in `KNOWN_GAPS` and document the 1.0 static type-checker compatibility matrix. |
| [#13](https://github.com/slime21023/lettia/issues/13) | P2 | Add CI in-process benchmark checks (`benchmarks.run_benchmark`) and a tag-triggered PyPI Trusted Publishing release workflow. |
| [#14](https://github.com/slime21023/lettia/issues/14) | P0 | Audit and freeze public APIs across all packages, add `SECURITY.md` and a SemVer deprecation policy, ship `0.9.0b1`, and release `1.0.0`. |

## Recommended execution sequence

Work through the milestones in the following order to unblock downstream tests and documentation early:

1. Unblock ASGI wrapper testing and coexistence first: [#1](https://github.com/slime21023/lettia/issues/1), [#2](https://github.com/slime21023/lettia/issues/2), [#4](https://github.com/slime21023/lettia/issues/4), and [#3](https://github.com/slime21023/lettia/issues/3).
2. Lock down global architecture invariants and HTTP helpers: [#8](https://github.com/slime21023/lettia/issues/8), [#6](https://github.com/slime21023/lettia/issues/6), and [#7](https://github.com/slime21023/lettia/issues/7).
3. Close all remaining checklist gaps and validate external ecosystem recipes: [#5](https://github.com/slime21023/lettia/issues/5), [#9](https://github.com/slime21023/lettia/issues/9), [#10](https://github.com/slime21023/lettia/issues/10), and [#11](https://github.com/slime21023/lettia/issues/11).
4. Finalize release automation, Beta soak, and the 1.0 API freeze: [#12](https://github.com/slime21023/lettia/issues/12), [#13](https://github.com/slime21023/lettia/issues/13), and [#14](https://github.com/slime21023/lettia/issues/14).

## See also

- [README.md](README.md) for current capabilities and explicit non-goals.
- [CHANGELOG.md](CHANGELOG.md) for completed release history.
- [spec/verification.md](spec/verification.md) for module-level behavioral verification status.
