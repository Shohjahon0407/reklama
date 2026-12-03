"""Live monitoring: chunk planning, orphan cleanup and per-hour coverage from contiguous live chunks."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tv import hour_load, live
from tv.settings import Channel
from tv.store import sync_sources
from tvdb.models import AdWindow, Block, Capture, HourLoad, Source

H = datetime(2026, 12, 3, 7, 0, tzinfo=timezone.utc)  # 12:00 Tashkent


def _source(db) -> int:
    sync_sources(db.Session, [Channel(channel_id=74, slug="zortv", title="ZO'R TV HD", enabled=True)])
    with db.Session() as s:
        return s.scalars(select(Source.id)).one()


def _chunk(db, sid, start, minutes=10, status="ok", processed=True, kind="live"):
    with db.Session.begin() as s:
        w = AdWindow(source_id=sid, start_at=start, end_at=start + timedelta(minutes=minutes), kind=kind,
                     status="processed" if processed else "captured")
        s.add(w)
        s.flush()
        c = Capture(source_id=sid, window_id=w.id, start_at=start, end_at=start + timedelta(minutes=minutes),
                    status=status, mode="archive", processed_at=start if processed else None)
        s.add(c)
        s.flush()
        return c.id


def test_next_chunk_continues_exactly_where_the_last_one_ended(db):
    sid = _source(db)
    now = H + timedelta(minutes=25)
    assert live.next_start(db.Session, sid, now, lag_sec=90, max_behind_sec=1800) == now - timedelta(seconds=90)
    _chunk(db, sid, H)
    _chunk(db, sid, H + timedelta(minutes=10))
    assert live.next_start(db.Session, sid, now, 90, 1800) == H + timedelta(minutes=20)
    # failed chunks and other kinds do not count
    _chunk(db, sid, H + timedelta(minutes=20), status="failed")
    _chunk(db, sid, H + timedelta(minutes=30), kind="full_hour")
    assert live.next_start(db.Session, sid, now, 90, 1800) == H + timedelta(minutes=20)


def test_a_chunk_ending_after_the_edge_is_still_continued_without_overlap(db):
    sid = _source(db)
    _chunk(db, sid, H)  # ends H+10, recorded quickly: now is only 40 s later, so the edge is before its end
    now = H + timedelta(minutes=10, seconds=40)
    assert live.next_start(db.Session, sid, now, 90, 1800) == H + timedelta(minutes=10)


def test_too_far_behind_jumps_to_the_live_edge(db):
    sid = _source(db)
    _chunk(db, sid, H)
    later = H + timedelta(hours=2)
    assert live.next_start(db.Session, sid, later, 90, 1800) == later - timedelta(seconds=90)


def test_orphaned_running_capture_is_marked_failed(db, settings):
    sid = _source(db)
    cid = _chunk(db, sid, H, status="running", processed=False)
    part = settings.capture_dir / "zortv" / "2026-12-03" / "123500-9.mp4.ts"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"G")
    assert live.orphan_cleanup(db.Session, capture_dir=settings.capture_dir) == 1
    assert not part.exists()
    with db.Session() as s:
        assert s.get(Capture, cid).status == "failed"
    assert live.orphan_cleanup(db.Session) == 0


def test_contiguous_live_chunks_make_a_full_hour(db, settings):
    sid = _source(db)
    caps = [_chunk(db, sid, H + timedelta(minutes=10 * i)) for i in range(6)]
    with db.Session.begin() as s:
        for m0, secs in ((8, 240), (31, 600)):  # one block crosses a chunk boundary
            b0 = H + timedelta(minutes=m0)
            s.add(Block(capture_id=caps[0], source_id=sid, start_at=b0, end_at=b0 + timedelta(seconds=secs),
                        method="cuts"))
    rows = hour_load.compute(db.Session, settings)
    assert len(rows) == 1
    r = rows[0]
    assert r.hour_start == H and r.covered_seconds == 3600 and r.ad_seconds == 840
    assert r.pct == pytest.approx(23.33)


def test_partial_live_hour_is_measured_but_marked_by_its_coverage(db, settings):
    sid = _source(db)
    _chunk(db, sid, H)
    _chunk(db, sid, H + timedelta(minutes=10))
    _chunk(db, sid, H + timedelta(minutes=58), minutes=4)  # 2 min in this hour, 2 min in the next: no rows
    rows = hour_load.compute(db.Session, settings)
    assert [(r.hour_start, r.covered_seconds) for r in rows] == [(H, 1320.0)]
    with db.Session() as s:
        assert len(list(s.scalars(select(HourLoad)))) == 1


class _FakeClient:
    def __init__(self, archive: bool):
        self.archive = archive
        self.shows = []

    def show(self, channel_id, video_format="dash"):
        self.shows.append(video_format)
        tpl = "https://api.itv.uz/hls/timeshift/1/{START_AT}/{SECONDS}/index.m3u8" if self.archive else "https://x/live.mpd"
        return {"files": {"timeshiftUrl": tpl, "streamUrl": f"https://x/live.{'m3u8' if video_format == 'hls' else 'mpd'}"}}

    def archive_url(self, feed, start_at, seconds=0):
        return feed["files"]["timeshiftUrl"].replace("{START_AT}", str(start_at)).replace("{SECONDS}", "0")

    def live_url(self, feed):
        return feed["files"]["streamUrl"] + "?updatedTime=1"


@pytest.mark.parametrize("archive", [True, False])
def test_chunk_uses_the_archive_or_else_the_live_hls_stream(db, settings, monkeypatch, archive):
    sid = _source(db)
    with db.Session() as s:
        src = s.get(Source, sid)
        s.expunge(src)
    seen = {}
    monkeypatch.setattr(live.cap_mod, "_record", lambda Session, st, source, cap, url, tr: seen.update(url=url, cap=cap) or cap)
    monkeypatch.setattr(live.cap_mod, "ensure_space", lambda st: None)
    client, feeds = _FakeClient(archive), {}
    cap = live.record_chunk(db.Session, settings, client, src, feeds, H, H + timedelta(minutes=10))
    if archive:
        assert seen["url"].startswith("https://api.itv.uz/hls/timeshift/1/") and cap.mode == "archive"
        assert client.shows == ["dash"]
    else:
        assert seen["url"] == "https://x/live.m3u8?updatedTime=1" and cap.mode == "live"
        assert client.shows == ["dash", "hls"]
    assert feeds[sid][2] is archive
    live.record_chunk(db.Session, settings, client, src, feeds, H + timedelta(minutes=10), H + timedelta(minutes=20))
    assert len(client.shows) == (1 if archive else 2)  # the feed is cached
    with db.Session() as s:
        assert {w.kind for w in s.scalars(select(AdWindow))} == {"live"}


def test_channels_continue_independently(db):
    sync_sources(db.Session, [Channel(channel_id=74, slug="zortv", title="ZO'R", enabled=True),
                              Channel(channel_id=8, slug="bolajon", title="Bolajon", enabled=True)])
    with db.Session() as s:
        a, b = s.scalars(select(Source.id).order_by(Source.id)).all()
    _chunk(db, a, H)
    now = H + timedelta(minutes=12)
    assert live.next_start(db.Session, a, now, 90, 1800) == H + timedelta(minutes=10)
    assert live.next_start(db.Session, b, now, 6, 30) == now - timedelta(seconds=6)


def test_monitor_takes_one_or_many_channels(db, settings):
    sid = _source(db)
    with db.Session() as s:
        src = s.get(Source, sid)
        s.expunge(src)
    assert live.LiveMonitor(db.Session, settings, src).sources == [src]
    m = live.LiveMonitor(db.Session, settings, [src, src])
    assert len(m.sources) == 2 and m.lag_for(src) == 90
    m.feeds[sid] = (0.0, {}, False)
    assert m.lag_for(src) == live.STREAM_LAG_SEC
