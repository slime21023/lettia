"""Unit tests for lettia.extensions.staticfiles."""

from pathlib import Path

import pytest

from lettia import App
from lettia.core import Context, HTTPError, Response
from lettia.extensions.staticfiles import StaticFiles, parse_range_header
from lettia.testing import TestClient, make_context


def test_parse_range_header_unit() -> None:
    # 1. Normal ranges
    r1 = parse_range_header("bytes=0-499", 1000)
    assert r1 != "ignore" and r1 != "unsatisfiable"
    assert r1.start == 0 and r1.end == 499 and r1.length == 500
    assert r1.content_range == "bytes 0-499/1000"

    # 2. Open-ended range
    r2 = parse_range_header("bytes=500-", 1000)
    assert r2 != "ignore" and r2 != "unsatisfiable"
    assert r2.start == 500 and r2.end == 999 and r2.length == 500

    # 3. Suffix range
    r3 = parse_range_header("bytes=-200", 1000)
    assert r3 != "ignore" and r3 != "unsatisfiable"
    assert r3.start == 800 and r3.end == 999 and r3.length == 200

    # 4. End clamped to file size
    r4 = parse_range_header("bytes=900-2000", 1000)
    assert r4 != "ignore" and r4 != "unsatisfiable"
    assert r4.start == 900 and r4.end == 999 and r4.length == 100

    # 5. Unsatisfiable range
    assert parse_range_header("bytes=1500-2000", 1000) == "unsatisfiable"
    assert parse_range_header("bytes=500-200", 1000) == "unsatisfiable"
    assert parse_range_header("bytes=-0", 1000) == "unsatisfiable"
    assert parse_range_header("bytes=0-10", 0) == "unsatisfiable"

    # 6. Ignored formats (fallback to 200 OK)
    assert parse_range_header(None, 1000) == "ignore"
    assert parse_range_header("characters=0-10", 1000) == "ignore"
    assert parse_range_header("bytes=0-10, 20-30", 1000) == "ignore"
    assert parse_range_header("bytes=abc-def", 1000) == "ignore"


def test_invalid_directory_raises_value_error(tmp_path: Path) -> None:
    non_existent = tmp_path / "does_not_exist"
    with pytest.raises(ValueError, match="does not exist"):
        _ = StaticFiles(non_existent)


@pytest.mark.asyncio
async def test_serve_file_returns_200_and_mime_type(tmp_path: Path) -> None:
    css_file = tmp_path / "theme.css"
    css_file.write_text("body { background: #000; }", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        resp = await client.get("/static/theme.css")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "text/css; charset=utf-8"
        assert resp.headers["accept-ranges"] == "bytes"
        assert int(resp.headers["content-length"]) == len(css_file.read_bytes())
        assert resp.text == "body { background: #000; }"
        assert "etag" in resp.headers
        assert "last-modified" in resp.headers


@pytest.mark.asyncio
async def test_serve_large_file_streams_chunks(tmp_path: Path) -> None:
    # 10 KB file with chunk size 2 KB
    large_data = b"X" * 10240
    data_file = tmp_path / "data.bin"
    data_file.write_bytes(large_data)

    app = App()
    StaticFiles.mount(app, prefix="/files", directory=tmp_path, chunk_size_bytes=2048)

    async with TestClient(app) as client:
        resp = await client.get("/files/data.bin")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/octet-stream"
        assert int(resp.headers["content-length"]) == 10240
        assert resp.content == large_data


@pytest.mark.asyncio
async def test_http_caching_etag_and_if_none_match(tmp_path: Path) -> None:
    doc = tmp_path / "info.txt"
    doc.write_text("cache test content", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        # First request
        resp1 = await client.get("/static/info.txt")
        assert resp1.status_code == 200
        etag = resp1.headers["etag"]
        last_modified = resp1.headers["last-modified"]

        # If-None-Match matches ETag -> 304 Not Modified
        resp2 = await client.get("/static/info.txt", headers={"if-none-match": etag})
        assert resp2.status_code == 304
        assert resp2.content == b""

        # If-Modified-Since matches -> 304 Not Modified
        resp3 = await client.get(
            "/static/info.txt", headers={"if-modified-since": last_modified}
        )
        assert resp3.status_code == 304
        assert resp3.content == b""


@pytest.mark.asyncio
async def test_range_request_partial_content_returns_206(tmp_path: Path) -> None:
    sample_file = tmp_path / "sample.txt"
    sample_file.write_text("0123456789abcdef", encoding="utf-8")  # 16 bytes

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path, chunk_size_bytes=8)

    async with TestClient(app) as client:
        # 1. Explicit range 0-4 (5 bytes)
        resp1 = await client.get("/static/sample.txt", headers={"range": "bytes=0-4"})
        assert resp1.status_code == 206
        assert resp1.headers["content-range"] == "bytes 0-4/16"
        assert resp1.headers["content-length"] == "5"
        assert resp1.text == "01234"

        # 2. Open-ended range 10- (6 bytes: abcdef)
        resp2 = await client.get("/static/sample.txt", headers={"range": "bytes=10-"})
        assert resp2.status_code == 206
        assert resp2.headers["content-range"] == "bytes 10-15/16"
        assert resp2.headers["content-length"] == "6"
        assert resp2.text == "abcdef"

        # 3. Suffix range -4 (last 4 bytes: cdef)
        resp3 = await client.get("/static/sample.txt", headers={"range": "bytes=-4"})
        assert resp3.status_code == 206
        assert resp3.headers["content-range"] == "bytes 12-15/16"
        assert resp3.headers["content-length"] == "4"
        assert resp3.text == "cdef"


@pytest.mark.asyncio
async def test_range_request_unsatisfiable_returns_416(tmp_path: Path) -> None:
    sample_file = tmp_path / "short.txt"
    sample_file.write_text("hello", encoding="utf-8")  # 5 bytes

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        resp = await client.get("/static/short.txt", headers={"range": "bytes=100-200"})
        assert resp.status_code == 416
        assert resp.headers["content-range"] == "bytes */5"


@pytest.mark.asyncio
async def test_path_traversal_attack_blocked_with_404(tmp_path: Path) -> None:
    pub_dir = tmp_path / "public"
    pub_dir.mkdir()
    secret = tmp_path / "secret.env"
    secret.write_text("SECRET_KEY=12345", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=pub_dir)

    async with TestClient(app) as client:
        resp1 = await client.get("/static/../secret.env")
        assert resp1.status_code == 404

        resp2 = await client.get("/static/%2e%2e/secret.env")
        assert resp2.status_code == 404

        resp3 = await client.get("/static/test.txt::$DATA")
        assert resp3.status_code == 404


@pytest.mark.asyncio
async def test_hidden_files_blocked_with_404(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("PRIVATE_CONFIG=true", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        resp = await client.get("/static/.env")
        assert resp.status_code == 404


@pytest.mark.asyncio
async def test_spa_fallback_serves_index_html(tmp_path: Path) -> None:
    index_file = tmp_path / "index.html"
    index_file.write_text("<html><body>SPA Root</body></html>", encoding="utf-8")

    bundle_file = tmp_path / "bundle.js"
    bundle_file.write_text("console.log('spa');", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/app", directory=tmp_path, html=True)

    async with TestClient(app) as client:
        # Existing file returns file
        resp_bundle = await client.get("/app/bundle.js")
        assert resp_bundle.status_code == 200
        assert resp_bundle.text == "console.log('spa');"

        # SPA route (e.g. /app/dashboard/settings) returns index.html
        resp_spa = await client.get("/app/dashboard/settings")
        assert resp_spa.status_code == 200
        assert "<html><body>SPA Root</body></html>" in resp_spa.text

        # Explicit missing asset (e.g. /app/missing-logo.png) returns 404
        resp_missing_asset = await client.get("/app/missing-logo.png")
        assert resp_missing_asset.status_code == 404


@pytest.mark.asyncio
async def test_mount_serves_root_directory_index(tmp_path: Path) -> None:
    index = tmp_path / "index.html"
    index.write_text("<h1>Home</h1>", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/docs", directory=tmp_path)

    async with TestClient(app) as client:
        # Accessing /docs (without slash) serves index.html
        resp1 = await client.get("/docs")
        assert resp1.status_code == 200
        assert resp1.text == "<h1>Home</h1>"

        # Accessing /docs/index.html serves index.html
        resp2 = await client.get("/docs/index.html")
        assert resp2.status_code == 200
        assert resp2.text == "<h1>Home</h1>"


@pytest.mark.asyncio
async def test_mount_at_the_root_serves_files_index_and_spa_routes(
    tmp_path: Path,
) -> None:
    (tmp_path / "index.html").write_text("<h1>Root</h1>", encoding="utf-8")
    (tmp_path / "app.js").write_text("run()", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/", directory=tmp_path, html=True)

    async with TestClient(app) as client:
        assert (await client.get("/")).text == "<h1>Root</h1>"
        assert (await client.get("/app.js")).text == "run()"
        assert (await client.get("/some/client/route")).text == "<h1>Root</h1>"
        assert (await client.get("/missing.png")).status_code == 404


@pytest.mark.asyncio
async def test_root_mount_leaves_more_specific_routes_alone(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<h1>Root</h1>", encoding="utf-8")

    async def hello(c: Context) -> Response:
        return c.text(200, "hello")

    app = App()
    app.get("/api/hello", hello)
    StaticFiles.mount(app, prefix="/", directory=tmp_path)

    async with TestClient(app) as client:
        assert (await client.get("/api/hello")).text == "hello"
        assert (await client.get("/")).text == "<h1>Root</h1>"


@pytest.mark.asyncio
async def test_if_none_match_accepts_lists_weak_tags_and_star(tmp_path: Path) -> None:
    (tmp_path / "info.txt").write_text("cache test content", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        etag = (await client.get("/static/info.txt")).headers["etag"]
        strong = etag.removeprefix("W/")

        async def status(value: str) -> int:
            resp = await client.get(
                "/static/info.txt", headers={"if-none-match": value}
            )
            return resp.status_code

        assert await status(f'"other", {etag}, "another"') == 304
        assert await status(strong) == 304  # weak comparison: W/ is ignored
        assert await status("*") == 304
        assert await status('"other", "another"') == 200


@pytest.mark.asyncio
async def test_if_modified_since_is_ignored_when_if_none_match_is_present(
    tmp_path: Path,
) -> None:
    (tmp_path / "info.txt").write_text("cache test content", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        first = await client.get("/static/info.txt")
        resp = await client.get(
            "/static/info.txt",
            headers={
                "if-none-match": '"stale"',
                "if-modified-since": first.headers["last-modified"],
            },
        )

        assert resp.status_code == 200
        assert resp.content == b"cache test content"


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


@pytest.mark.asyncio
async def test_symlinks_are_404_unless_follow_symlinks_is_set(tmp_path: Path) -> None:
    pub = tmp_path / "pub"
    sub = pub / "sub"
    sub.mkdir(parents=True)
    real_file = pub / "real.txt"
    real_file.write_text("ok", encoding="utf-8")
    sub_file = sub / "a.txt"
    sub_file.write_text("sub", encoding="utf-8")
    _symlink_or_skip(pub / "link.txt", real_file)
    _symlink_or_skip(pub / "linkdir", sub)

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=pub)
    async with TestClient(app) as client:
        assert (await client.get("/static/link.txt")).status_code == 404
        assert (await client.get("/static/linkdir/a.txt")).status_code == 404
        assert (await client.get("/static/real.txt")).status_code == 200

    allowed_app = App()
    StaticFiles.mount(
        allowed_app, prefix="/static", directory=pub, follow_symlinks=True
    )
    async with TestClient(allowed_app) as client:
        assert (await client.get("/static/link.txt")).status_code == 200


@pytest.mark.asyncio
async def test_a_symlinked_directory_is_404_unless_follow_symlinks_is_set(
    tmp_path: Path,
) -> None:
    pub = tmp_path / "pub"
    pub.mkdir()
    (pub / "real.txt").write_text("ok", encoding="utf-8")
    rootlink = tmp_path / "rootlink"
    _symlink_or_skip(rootlink, pub)

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=rootlink)
    async with TestClient(app) as client:
        assert (await client.get("/static/real.txt")).status_code == 404

    allowed_app = App()
    StaticFiles.mount(
        allowed_app, prefix="/static", directory=rootlink, follow_symlinks=True
    )
    async with TestClient(allowed_app) as client:
        assert (await client.get("/static/real.txt")).status_code == 200


def test_parse_range_header_ignores_malformed_ranges_on_an_empty_file() -> None:
    assert parse_range_header("bytes=-", 0) == "ignore"
    assert parse_range_header("bytes=abc-def", 0) == "ignore"
    assert parse_range_header("bytes=0-abc", 0) == "ignore"
    assert parse_range_header("bytes=-5", 0) == "unsatisfiable"


@pytest.mark.asyncio
async def test_a_directory_serves_its_own_index(tmp_path: Path) -> None:
    guide = tmp_path / "guide"
    guide.mkdir()
    (guide / "index.html").write_text("<h1>Guide</h1>", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        resp = await client.get("/static/guide")
        assert resp.status_code == 200
        assert resp.text == "<h1>Guide</h1>"


@pytest.mark.asyncio
async def test_a_custom_index_name_is_served_for_directories(tmp_path: Path) -> None:
    (tmp_path / "home.html").write_text("home", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path, index_name="home.html")

    async with TestClient(app) as client:
        resp = await client.get("/static")
        assert resp.status_code == 200
        assert resp.text == "home"


@pytest.mark.asyncio
async def test_a_directory_without_an_index_is_404(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        resp = await client.get("/static/empty")
        assert resp.status_code == 404


@pytest.mark.asyncio
async def test_html_mode_serves_the_root_index_for_a_directory_without_one(
    tmp_path: Path,
) -> None:
    (tmp_path / "index.html").write_text("<h1>Root</h1>", encoding="utf-8")
    (tmp_path / "empty").mkdir()

    app = App()
    StaticFiles.mount(app, prefix="/app", directory=tmp_path, html=True)

    async with TestClient(app) as client:
        resp = await client.get("/app/empty")
        assert resp.status_code == 200
        assert resp.text == "<h1>Root</h1>"


@pytest.mark.asyncio
async def test_html_mode_without_a_root_index_is_404(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    app = App()
    StaticFiles.mount(app, prefix="/app", directory=tmp_path, html=True)

    async with TestClient(app) as client:
        assert (await client.get("/app/empty")).status_code == 404
        assert (await client.get("/app/some/route")).status_code == 404


@pytest.mark.asyncio
async def test_nul_bytes_in_the_path_are_404(tmp_path: Path) -> None:
    handler = StaticFiles(tmp_path)
    with pytest.raises(HTTPError) as caught:
        await handler(make_context(path_params={"*": "a\x00.txt"}))
    assert caught.value.status == 404


@pytest.mark.asyncio
async def test_allow_hidden_serves_dotfiles(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("PRIVATE_CONFIG=true", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path, allow_hidden=True)

    async with TestClient(app) as client:
        resp = await client.get("/static/.env")
        assert resp.status_code == 200
        assert resp.text == "PRIVATE_CONFIG=true"


@pytest.mark.asyncio
async def test_cache_control_is_sent_unless_disabled(tmp_path: Path) -> None:
    (tmp_path / "info.txt").write_text("cache test content", encoding="utf-8")

    app_default = App()
    StaticFiles.mount(app_default, prefix="/static", directory=tmp_path)

    app_disabled = App()
    StaticFiles.mount(
        app_disabled, prefix="/static", directory=tmp_path, cache_control=None
    )

    async with TestClient(app_default) as client_default:
        resp_default = await client_default.get("/static/info.txt")
        assert resp_default.status_code == 200
        assert resp_default.headers["cache-control"] == "public, max-age=3600"

    async with TestClient(app_disabled) as client_disabled:
        resp_disabled = await client_disabled.get("/static/info.txt")
        assert resp_disabled.status_code == 200
        assert "cache-control" not in resp_disabled.headers


@pytest.mark.asyncio
async def test_unparsable_or_older_if_modified_since_serves_the_file(
    tmp_path: Path,
) -> None:
    (tmp_path / "info.txt").write_text("cache test content", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        resp_bad = await client.get(
            "/static/info.txt", headers={"if-modified-since": "not a date"}
        )
        assert resp_bad.status_code == 200
        assert resp_bad.content == b"cache test content"

        resp_old = await client.get(
            "/static/info.txt",
            headers={"if-modified-since": "Thu, 01 Jan 1970 00:00:00 GMT"},
        )
        assert resp_old.status_code == 200
        assert resp_old.content == b"cache test content"


@pytest.mark.asyncio
async def test_static_files_refuse_other_methods_and_answer_head_without_a_body(
    tmp_path: Path,
) -> None:
    (tmp_path / "info.txt").write_text("cache test content", encoding="utf-8")

    app = App()
    StaticFiles.mount(app, prefix="/static", directory=tmp_path)

    async with TestClient(app) as client:
        post = await client.post("/static/info.txt")
        assert post.status_code == 405
        assert post.headers["allow"] == "GET, HEAD"

        head = await client.head("/static/info.txt")
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["content-length"] == "18"


async def test_staticfiles_exports_byte_range_handles_repeated_inm_and_large_range(
    tmp_path: Path,
) -> None:
    import lettia.extensions.staticfiles as sf_mod

    assert "ByteRange" in sf_mod.__all__
    assert sf_mod.ByteRange is not None

    payload = b"0123456789" * 20  # 200 bytes
    (tmp_path / "big.bin").write_bytes(payload)

    app = App()
    StaticFiles.mount(app, "/static", tmp_path, chunk_size_bytes=16)

    async with TestClient(app) as client:
        first = await client.get("/static/big.bin")
        etag = first.headers["etag"]

        # Repeated If-None-Match headers where the second header matches.
        not_mod = await client.get(
            "/static/big.bin",
            headers=[("if-none-match", '"other"'), ("if-none-match", etag)],
        )
        assert not_mod.status_code == 304

        # 206 range larger than chunk_size_bytes (16 bytes) streams across chunks.
        partial = await client.get("/static/big.bin", headers={"range": "bytes=10-89"})
        assert partial.status_code == 206
        assert partial.content == payload[10:90]
        assert partial.headers["content-range"] == "bytes 10-89/200"
