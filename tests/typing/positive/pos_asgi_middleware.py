"""Positive fixture: from_asgi_middleware accepts classes and factories."""

from starlette.middleware.gzip import GZipMiddleware

from lettia import App
from lettia.core import ASGIApp, Middleware, from_asgi_middleware


def custom_factory(app: ASGIApp) -> ASGIApp:
    return GZipMiddleware(app, minimum_size=256)


def check_from_asgi_middleware() -> None:
    app = App()
    mw1: Middleware = from_asgi_middleware(GZipMiddleware, minimum_size=500)
    mw2: Middleware = from_asgi_middleware(custom_factory)
    app.use(mw1, mw2)
    app.group("/v1", mw1)
