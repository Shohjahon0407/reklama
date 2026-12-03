"""tv.hls against a fake iTV timeshift playlist: a 12-segment window that moves in real time and whose
EXT-X-MEDIA-SEQUENCE jumps on every reload (the behaviour that made ffmpeg record the window in a loop)."""

from datetime import datetime, timedelta, timezone

import httpx
import numpy as np
import pytest

from tv import fingerprint as fpm
from tv.hls import Protected, fetch_range, parse_media_playlist
from tv.media import MediaError

T0 = datetime(2026, 12, 2, 16, 0, 1, tzinfo=timezone.utc)
SEG = 4


class FakeArchive:
    def __init__(self, missing: set[int] = frozenset(), key: bool = False, window: int = 12):
        self.t = 0.0  # seconds since the request
        self.reloads = 0
        self.missing, self.key, self.window = missing, key, window
        self.segment_gets: list[int] = []

    def clock(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.t += sec

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(".m3u8"):
            self.reloads += 1
            first = int(self.t // SEG)
            lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:4", f"#EXT-X-MEDIA-SEQUENCE:{2415 + 24 * self.reloads}"]
            if self.key:
                lines.append('#EXT-X-KEY:METHOD=AES-128,URI="k"')
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{(T0 + timedelta(seconds=SEG * first)).isoformat()}")
            for i in range(first, first + self.window):
                if i in self.missing:
                    continue
                at = T0 + timedelta(seconds=SEG * i)
                if self.missing:  # after a hole the clock needs its own anchor
                    lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{at.isoformat()}")
                lines += [f"#EXTINF:{SEG}.000,", f"dvr-{at:%Y/%m/%d/%H/%M/%S}-04000.ts?i={i}"]
            return httpx.Response(200, text="\n".join(lines) + "\n")
        i = int(request.url.params["i"])
        self.segment_gets.append(i)
        self.t += 0.2
        return httpx.Response(200, content=f"<{i}>".encode())


def _client(fake: FakeArchive) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handler), base_url="https://s")


def _run(fake, tmp_path, start_off, seconds, **kw):
    out = tmp_path / "x.ts"
    with _client(fake) as c:
        res = fetch_range("https://s/1016/tracks-v1a1/timeshift_rel-1.m3u8",
                          T0 + timedelta(seconds=start_off), T0 + timedelta(seconds=start_off + seconds), out,
                          client=c, timeout_sec=10_000, clock=fake.clock, sleep=fake.sleep, **kw)
    return res, out.read_bytes()


def test_each_segment_is_written_once_in_order_past_the_window(tmp_path):
    fake = FakeArchive()
    res, data = _run(fake, tmp_path, 0, 200)  # 50 segments, the window shows 12
    assert data == b"".join(f"<{i}>".encode() for i in range(50))
    assert fake.segment_gets == list(range(50)) and res.segments == 50 and not res.gaps
    assert res.first == T0 and res.until == T0 + timedelta(seconds=200)
    assert fake.reloads > 10  # it really waited for the window to move


def test_range_inside_a_segment_starts_with_that_segment(tmp_path):
    res, data = _run(FakeArchive(), tmp_path, 6, 10)  # 6..16 s -> segments 1, 2, 3
    assert data == b"<1><2><3>" and res.first == T0 + timedelta(seconds=4)


def test_gap_is_reported_not_hidden(tmp_path):
    res, data = _run(FakeArchive(missing={3}), tmp_path, 0, 40)
    assert b"<3>" not in data and data.startswith(b"<0><1><2><4>")
    assert res.gaps == [((T0 + timedelta(seconds=12)).isoformat(), 4.0)] and res.missing_sec == 4.0


def test_protection_marker_on_a_reload_stops(tmp_path):
    with pytest.raises(Protected):
        _run(FakeArchive(key=True), tmp_path, 0, 40)


def test_stalled_playlist_fails(tmp_path):
    fake = FakeArchive()
    fake.handler_orig = fake.handler

    def frozen(request):
        if request.url.path.endswith(".m3u8"):
            fake.t, saved = 0.0, fake.t  # the server's window never moves
            r = fake.handler_orig(request)
            fake.t = saved
            return r
        return fake.handler_orig(request)

    out = tmp_path / "x.ts"
    with httpx.Client(transport=httpx.MockTransport(frozen)) as c, pytest.raises(MediaError, match="no new segment"):
        fetch_range("https://s/p.m3u8", T0, T0 + timedelta(seconds=200), out, client=c, timeout_sec=10_000,
                    stall_sec=30, clock=fake.clock, sleep=fake.sleep)


def test_parse_uses_program_date_time_not_sequence():
    segs, ended = parse_media_playlist(
        "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:9\n#EXT-X-PROGRAM-DATE-TIME:2026-12-02T16:00:01Z\n"
        "#EXTINF:4.000,\na.ts\n#EXTINF:4.000,\nb.ts\n#EXT-X-ENDLIST\n")
    assert [(s.uri, s.start.second) for s in segs] == [("a.ts", 1), ("b.ts", 5)] and ended


def test_loop_detector_flags_a_window_read_in_a_loop():
    rng = np.random.default_rng(1)
    period = fpm.sec_to_items(44)
    looped = np.tile(rng.integers(0, 2 ** 32, period, dtype=np.uint32), 8)
    share, lag = fpm.loop_share(looped)
    assert share > 0.8 and abs(lag - 44) < 0.5
    real = rng.integers(0, 2 ** 32, period * 8, dtype=np.uint32)
    assert fpm.loop_share(real)[0] < 0.05
