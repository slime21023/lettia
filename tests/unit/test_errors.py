from collections.abc import Callable

import pytest

from lettia.core import ClientDisconnect, Forbidden, HTTPError, Unauthorized


def test_http_error_carries_status_title_and_optional_detail() -> None:
    err = HTTPError(404, "Not Found", "no such user")

    assert (err.status, err.title, err.detail) == (404, "Not Found", "no such user")


def test_http_error_detail_defaults_to_none() -> None:
    assert HTTPError(400, "Bad Request").detail is None


def test_http_error_str_is_status_and_title() -> None:
    assert str(HTTPError(413, "Payload Too Large")) == "413 Payload Too Large"


@pytest.mark.parametrize("status", [99, 200, 399, 600])
def test_http_error_outside_error_range_is_rejected(status: int) -> None:
    with pytest.raises(ValueError, match="status"):
        HTTPError(status, "x")


@pytest.mark.parametrize(
    ("cls", "status", "title"),
    [(Unauthorized, 401, "Unauthorized"), (Forbidden, 403, "Forbidden")],
)
def test_guard_errors_are_http_errors_with_fixed_status(
    cls: Callable[[], HTTPError], status: int, title: str
) -> None:
    err = cls()

    assert isinstance(err, HTTPError)
    assert (err.status, err.title, err.detail) == (status, title, None)


def test_guard_error_accepts_a_detail() -> None:
    assert Forbidden("admin only").detail == "admin only"


def test_client_disconnect_is_not_an_http_error() -> None:
    assert not issubclass(ClientDisconnect, HTTPError)
    assert issubclass(ClientDisconnect, Exception)


def test_http_error_headers_default_to_empty() -> None:
    assert HTTPError(404, "Not Found").headers == {}


def test_http_error_carries_response_headers() -> None:
    err = HTTPError(405, "Method Not Allowed", headers={"allow": "GET, HEAD"})

    assert err.headers == {"allow": "GET, HEAD"}


def test_http_error_headers_are_not_shared_between_instances() -> None:
    first, second = HTTPError(400, "a"), HTTPError(400, "b")

    first.headers["x"] = "1"

    assert second.headers == {}


def test_http_error_extensions_default_to_empty() -> None:
    assert HTTPError(422, "Unprocessable Entity").extensions == {}


def test_http_error_carries_problem_extension_members() -> None:
    err = HTTPError(422, "x", extensions={"errors": [{"path": "$.a"}]})

    assert err.extensions == {"errors": [{"path": "$.a"}]}


@pytest.mark.parametrize("member", ["type", "title", "status", "detail"])
def test_http_error_extensions_cannot_replace_standard_members(member: str) -> None:
    with pytest.raises(ValueError, match=member):
        HTTPError(400, "x", extensions={member: "nope"})


@pytest.mark.parametrize("cls", [Unauthorized, Forbidden])
def test_guard_errors_accept_response_headers(
    cls: type[Unauthorized] | type[Forbidden],
) -> None:
    err = cls("nope", headers={"www-authenticate": "Bearer"})

    assert err.detail == "nope"
    assert err.headers == {"www-authenticate": "Bearer"}


def test_startup_error_formats_bullet_list_and_stores_problems() -> None:
    from lettia.core import StartupError

    err = StartupError(["first problem", "second problem"])

    assert err.problems == ["first problem", "second problem"]
    assert str(err) == "startup checks failed:\n- first problem\n- second problem"


def test_problem_response_allows_non_error_status_and_extension_keys_directly() -> None:
    import msgspec

    from lettia.core import problem_response

    res = problem_response(200, "Custom", extensions={"status": 999, "extra": "ok"})

    assert res.status == 200
    assert isinstance(res.body, bytes)
    payload = msgspec.json.decode(res.body)
    assert payload["status"] == 999
    assert payload["extra"] == "ok"
