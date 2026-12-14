"""Positive fixture: App(redirect_slashes=...) accepts bool, 307, and 308."""

from lettia import App
from lettia.core import App as CoreApp


def check_redirect_slashes_types() -> None:
    _a1 = App(redirect_slashes=False)
    _a2 = App(redirect_slashes=True)
    _a3 = App(redirect_slashes=307)
    _a4 = App(redirect_slashes=308)
    _c1 = CoreApp(redirect_slashes=True)
    _c2 = CoreApp(redirect_slashes=308)
    _ = (_a1, _a2, _a3, _a4, _c1, _c2)
