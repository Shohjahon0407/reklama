import httpx
import pytest
from sqlalchemy import select

from db.models import Media
from parser.channels import ChannelCfg
from parser.fetcher import Fetcher
from parser.media import MediaStore
from parser.parse import ParsedMedia, parse_channel_page
from parser.safety import check_head, guess_mime, is_blocked_mime, is_blocked_name, parse_size
from tests.conftest import jpeg_bytes, load_fixture

ZIP = b"PK\x03\x04\x14\x00\x00\x00\x08\x00" + b"\x00" * 200
EXE = b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 200
RANDOM = bytes(range(7, 250))


def files_under(root):
    return sorted(p for p in root.rglob("*") if p.is_file())


def test_blocklists():
    assert is_blocked_name("KUPON100.   .apk") and is_blocked_name("https://x.io/dl/1xbet.APK?x=1")
    assert is_blocked_name("setup.exe") and is_blocked_name("game.zip") and not is_blocked_name("narxlar.pdf")
    assert is_blocked_mime("application/vnd.android.package-archive")
    assert is_blocked_mime("application/x-zip-compressed") and not is_blocked_mime("image/jpeg")
    assert guess_mime("a.apk") == "application/vnd.android.package-archive"
    assert parse_size("44.3 MB") == 46451917 and parse_size("512 KB") == 524288 and parse_size("?") is None


@pytest.mark.parametrize("head,expect,ok", [
    (jpeg_bytes("x")[:64], "image", True),
    (ZIP[:64], "image", False),
    (EXE[:64], None, False),
    (RANDOM[:64], "image", False),
    (b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 40, "video", True),
    (b"\x00\x00\x00\x18ftypmp42", "image", False),
])
def test_check_head(head, expect, ok):
    assert (check_head(head, expect) is None) is ok


def test_apk_documents_are_metadata_only():
    page = parse_channel_page(load_fixture("s_uzb_tekin_kupon_nov.html"))
    docs = [m for p in page.posts for m in p.media if m.type == "document"]
    assert docs, "fixture should contain the APK posts"
    d = docs[0]
    assert d.url is None and d.page_url.startswith("https://t.me/UZB_TEKIN_KUPON/")
    assert d.meta == {"file_name": "KUPON100.   .apk", "size_text": "44.3 MB", "size_bytes": 46451917,
                      "mime": "application/vnd.android.package-archive"}


def make_store(settings, handler, requests=None):
    def wrapped(request):
        if requests is not None:
            requests.append(str(request.url))
        return handler(request)

    async def no_sleep(_):
        return None

    fetcher = Fetcher(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(wrapped)), sleep=no_sleep)
    return MediaStore(settings.data_dir, fetcher, settings.media, settings.videos), fetcher


async def test_documents_never_downloaded_even_with_url(settings):
    requests = []
    store, f = make_store(settings, lambda r: httpx.Response(200, content=ZIP), requests)
    async with f:
        apk = await store.store(ParsedMedia("document", "document", 0, "https://cdn.example/x.apk",
                                            meta={"file_name": "1xbet_bonus.apk", "mime": None}))
        pdf = await store.store(ParsedMedia("document", "document", 1, "https://cdn.example/x.pdf",
                                            meta={"file_name": "narxlar.pdf", "mime": "application/pdf"}))
    assert apk.status == "skipped_unsafe" and pdf.status == "unavailable"
    assert requests == [] and files_under(settings.data_dir / "media") == []


@pytest.mark.parametrize("url,body,ctype", [
    ("https://cdn4.telesco.pe/file/abc.jpg", ZIP, "image/jpeg"),  # an APK served as an "image"
    ("https://cdn4.telesco.pe/file/abc.jpg", EXE, "image/jpeg"),
    ("https://cdn4.telesco.pe/file/abc.jpg", RANDOM, "image/jpeg"),  # unknown binary
    ("https://cdn4.telesco.pe/file/abc", jpeg_bytes("y"), "application/zip"),  # declared archive
    ("https://cdn4.telesco.pe/file/game.apk", jpeg_bytes("z"), "image/jpeg"),  # blocked by URL, never requested
])
async def test_dangerous_downloads_never_touch_disk(settings, url, body, ctype):
    requests = []
    store, f = make_store(settings, lambda r: httpx.Response(200, content=body, headers={"Content-Type": ctype}),
                          requests)
    async with f:
        res = await store.store(ParsedMedia("image", "photo", 0, url))
    assert res.status == "skipped_unsafe" and res.local_path is None
    assert files_under(settings.data_dir / "media") == []
    if url.endswith(".apk"):
        assert requests == []


async def test_real_image_still_stored(settings):
    body = jpeg_bytes("ok")
    store, f = make_store(settings, lambda r: httpx.Response(200, content=body, headers={"Content-Type": "image/jpeg"}))
    async with f:
        res = await store.store(ParsedMedia("image", "photo", 0, "https://cdn4.telesco.pe/file/ok.jpg"))
    assert res.status == "stored"
    assert [p.suffix for p in files_under(settings.data_dir / "media")] == [".jpg"]


async def test_collecting_an_apk_channel_stores_no_installer(env):
    env.tg.page("/s/uzb_tekin_kupon", load_fixture("s_uzb_tekin_kupon_nov.html"))
    env.tg.page("/s/uzb_tekin_kupon?before=29784", load_fixture("s_kunuz_before_1.html"))
    env.store.sync_sources([ChannelCfg("uzb_tekin_kupon", "gambling", tier="high")])
    await env.runner.run_cycle("run-once")
    with env.store.Session() as s:
        docs = s.scalars(select(Media).where(Media.type == "document")).all()
    assert docs and all(d.status == "skipped_unsafe" for d in docs)
    assert docs[0].meta["file_name"] == "KUPON100.   .apk" and docs[0].size_bytes == 46451917
    assert docs[0].mime == "application/vnd.android.package-archive" and docs[0].local_path is None
    stored = files_under(env.settings.data_dir / "media")
    assert stored and all(p.suffix in (".jpg", ".mp4", ".webp", ".png") for p in stored)
    assert not any(p.read_bytes()[:2] in (b"PK", b"MZ") for p in stored)
