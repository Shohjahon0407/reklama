import httpx
import pytest

from parser.fetcher import FetchError, Fetcher
from parser.media import MediaStore
from parser.parse import ParsedMedia
from tests.conftest import jpeg_bytes, load_fixture


def make_fetcher(settings, handler, sleeps):
    async def sleep(s):
        sleeps.append(s)

    return Fetcher(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), sleep=sleep)


async def test_retries_429_respecting_retry_after(settings):
    calls, sleeps = [], []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, text=load_fixture("s_kunuz.html"))

    async with make_fetcher(settings, handler, sleeps) as f:
        page = await f.fetch_channel_page("kunuz")
    assert page.status == "ok" and len(calls) == 2
    assert sleeps and sleeps[0] >= 7
    assert page.sha256 and page.captured_at.tzinfo is not None


async def test_gives_up_after_5xx(settings):
    calls, sleeps = [], []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    async with make_fetcher(settings, handler, sleeps) as f:
        with pytest.raises(FetchError):
            await f.fetch_channel_page("kunuz")
    assert len(calls) == settings.http.max_retries + 1
    assert sleeps == sorted(sleeps)  # exponential backoff grows


async def test_transport_errors_are_retried(settings):
    calls, sleeps = [], []

    def handler(request):
        calls.append(request)
        if len(calls) < 3:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, text="ok")

    async with make_fetcher(settings, handler, sleeps) as f:
        resp = await f.get("https://t.me/s/kunuz")
    assert resp.status_code == 200 and len(calls) == 3


@pytest.mark.parametrize(
    "landing,expected",
    [("info_kunuz.html", "preview_disabled"), ("info_paymeuz.html", "not_found")],
)
async def test_redirect_is_classified(settings, landing, expected):
    def handler(request):
        if request.url.path.startswith("/s/"):
            return httpx.Response(302, headers={"Location": "https://t.me/x"})
        return httpx.Response(200, text=load_fixture(landing))

    async with make_fetcher(settings, handler, []) as f:
        page = await f.fetch_channel_page("x")
    assert page.status == expected
    assert page.html is None


async def test_download_limits(settings, tmp_path):
    body = jpeg_bytes("a")
    tmp_dir = tmp_path / "dl"

    def handler(request):
        if request.url.path == "/declared-big.jpg":
            return httpx.Response(200, headers={"Content-Length": str(10**9)}, content=b"x")
        if request.url.path == "/streamed-big.bin":
            async def chunks():  # no Content-Length: the limit must hold while streaming
                for _ in range(5):
                    yield b"x" * 1000

            return httpx.Response(200, content=chunks())
        return httpx.Response(200, content=body, headers={"Content-Type": "image/jpeg"})

    async with make_fetcher(settings, handler, []) as f:
        assert (await f.download("https://cdn/declared-big.jpg", tmp_dir, 1000)).status == "too_large"
        big = await f.download("https://cdn/streamed-big.bin", tmp_dir, 1000)
        assert big.status == "too_large" and big.tmp_path is None
        ok = await f.download("https://cdn/a.jpg", tmp_dir, 10**6)
    assert ok.status == "ok" and ok.size_bytes == len(body)
    assert ok.tmp_path.read_bytes() == body
    assert list(tmp_dir.iterdir()) == [ok.tmp_path]  # nothing else left behind


async def test_media_store_dedups_and_records_unavailable(settings):
    body = jpeg_bytes("same")

    def handler(request):
        return httpx.Response(200, content=body, headers={"Content-Type": "image/jpeg"})

    async with make_fetcher(settings, handler, []) as f:
        store = MediaStore(settings.data_dir, f, settings.media, settings.videos)
        a = await store.store(ParsedMedia("image", "photo", 0, "https://cdn/file/a.jpg?token=1"))
        b = await store.store(ParsedMedia("image", "photo", 1, "https://cdn/file/b.jpg?token=2"))
        big = await store.store(ParsedMedia("video", "video", 2, None, unavailable_reason="Media is too big"))
        doc = await store.store(ParsedMedia("document", "document", 3, None, unavailable_reason="no url"))

    assert a.status == b.status == "stored"
    assert a.sha256 == b.sha256 and a.local_path == b.local_path
    assert a.local_path == f"media/{a.sha256[:2]}/{a.sha256}.jpg"  # relative to door1_data
    assert (settings.data_dir / a.local_path).read_bytes() == body
    assert (a.width, a.height, a.mime) == (8, 6, "image/jpeg")
    assert len(list((settings.data_dir / "media").rglob("*.jpg"))) == 1
    assert big.status == "deferred" and big.local_path is None
    assert doc.status == "unavailable"
    assert big.fingerprint == "video:video::x"


async def test_bad_media_url_fails_only_that_media(settings):
    def handler(request):
        return httpx.Response(200, content=b"x")

    async with make_fetcher(settings, handler, []) as f:
        store = MediaStore(settings.data_dir, f, settings.media, settings.videos)
        res = await store.store(ParsedMedia("image", "sticker", 0, "data:image/svg+xml;base64,AAAA"))
    assert res.status == "failed" and res.local_path is None
