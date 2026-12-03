"""TV live page: the relay only rewrites archive segments, never proxies anything else."""

import pytest

from panel.pages import tv_live

PLAYLIST = """#EXTM3U
#EXT-X-TARGETDURATION:4
#EXT-X-MEDIA-SEQUENCE:29005
#EXT-X-PROGRAM-DATE-TIME:2026-12-03T07:38:45Z
#EXTINF:4.000,
dvr-2026/12/03/07/38/45-04000.ts
#EXTINF:4.000,
https://evil.example/steal.ts
#EXTINF:4.000,
dvr-2026/12/03/07/38/49-04000.ts
"""


def test_playlist_rewrite_keeps_only_archive_segments():
    out = tv_live.rewrite_playlist(PLAYLIST, "zortv")
    assert "/tv/live/zortv/seg/dvr-2026/12/03/07/38/45-04000.ts" in out
    assert "/tv/live/zortv/seg/dvr-2026/12/03/07/38/49-04000.ts" in out
    assert "evil" not in out and out.count("#EXTINF") == 2
    assert "#EXT-X-PROGRAM-DATE-TIME" in out


def test_protected_playlist_is_refused():
    with pytest.raises(tv_live.LiveUnavailable):
        tv_live.rewrite_playlist("#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI=\"skd://x\"\n", "zortv")


@pytest.mark.parametrize("path", ["../../etc/passwd", "dvr-2026/12/03/07/38/45-04000.ts/../x",
                                  "https://evil.example/a.ts", "dvr-26/1/3/7/38/45-4.ts"])
def test_segment_paths_outside_the_archive_grid_are_404(client, path):
    tv_live._sessions["zortv"] = tv_live.Upstream("https://stream9.itv.uz/t/x/e/1/1016/tracks-v1a1/p.m3u8", 0)
    try:
        assert client.get(f"/tv/live/zortv/seg/{path}").status_code == 404
    finally:
        tv_live._sessions.clear()


def test_segment_without_an_open_session_is_404(client):
    tv_live._sessions.clear()
    assert client.get("/tv/live/zortv/seg/dvr-2026/12/03/07/38/45-04000.ts").status_code == 404


def test_live_page_renders_player_and_feed(client, monkeypatch):
    monkeypatch.setattr(tv_live, "channels", lambda: [{"slug": "zortv", "title": "ZO'R TV HD", "id": 74}])
    html = client.get("/tv/live").text
    assert 'data-src="/tv/live/zortv/index.m3u8"' in html and "hls-1.5.20.min.js" in html
    assert 'hx-get="/partials/tv-live-feed"' in html


def test_live_page_without_channels(client, monkeypatch):
    monkeypatch.setattr(tv_live, "channels", lambda: [])
    r = client.get("/tv/live")
    assert r.status_code == 200 and "Yoqilgan TV kanal yo'q" in r.text


def test_live_stream_segments_without_dvr_prefix_are_relayed():
    text = PLAYLIST.replace("dvr-2026/12/03/07/38/45", "2026/12/03/07/38/45")
    out = tv_live.rewrite_playlist(text, "sevimli")
    assert "/tv/live/sevimli/seg/2026/12/03/07/38/45-04000.ts" in out
    assert "/tv/live/sevimli/seg/dvr-2026/12/03/07/38/49-04000.ts" in out and "evil" not in out


@pytest.mark.parametrize("path", ["2026/12/03/07/38/45-04000.ts/../../x", "x2026/12/03/07/38/45-04000.ts"])
def test_live_segment_traversal_is_404(client, path):
    tv_live._sessions["sevimli"] = tv_live.Upstream("https://stream2.itv.uz/t/x/e/1/1017/tracks-v1a1/mono.m3u8", 0)
    try:
        assert client.get(f"/tv/live/sevimli/seg/{path}").status_code == 404
    finally:
        tv_live._sessions.clear()
