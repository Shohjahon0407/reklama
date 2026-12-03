"""A recording whose processing stopped half-way is built again on the next run: an airing that starts at the
instant of a known one must not fail it (2026-12-03: UNIQUE airings.source_id, start_at stopped live processing
for an hour), and its blocks must not be written twice."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from tv import process
from tv.process import Piece, Processor
from tv.settings import Channel
from tv.store import sync_sources
from tvdb.models import Airing, Block, Capture, Creative, Source

T0 = datetime(2026, 12, 2, 16, 10, tzinfo=timezone.utc)


def setup(db):
    sync_sources(db.Session, [Channel(channel_id=74, slug="zortv", title="ZO'R TV HD", enabled=True)])
    with db.Session.begin() as s:
        src = s.scalars(select(Source)).one()
        cap = Capture(source_id=src.id, start_at=T0, end_at=T0 + timedelta(minutes=10), status="ok", processed_at=T0)
        spot = Creative(fingerprint=b"\0" * 8, duration_sec=9.41)
        longer = Creative(fingerprint=b"\0" * 8, duration_sec=38.89)
        s.add_all([cap, spot, longer])
        s.flush()
        ids = cap.id, spot.id, longer.id
    with db.Session() as s:
        cap, src = s.get(Capture, ids[0]), s.scalars(select(Source)).one()
        s.expunge_all()
    return cap, src, ids[1], ids[2]


def test_a_longer_cut_at_the_instant_of_a_known_airing_is_that_airing(db, settings):
    cap, _src, spot, longer = setup(db)
    p = Processor(db.Session, settings)
    assert p._add_airing(spot, cap, 480.585669, 490.0, None, None)
    # overlap 9.4 s of 38.9 s is under SAME_AIRING_SHARE, but the start instant is taken: not a second airing
    assert not p._add_airing(longer, cap, 480.585669, 519.471353, 0.04, None)
    assert p._add_airing(longer, cap, 600.0, 638.9, 0.04, None)  # another instant is another airing
    with db.Session() as s:
        rows = [(a.creative_id, round((a.end_at - a.start_at).total_seconds(), 1))
                for a in s.scalars(select(Airing).order_by(Airing.start_at))]
    assert rows == [(spot, 9.4), (longer, 38.9)]


def test_a_rebuilt_recording_reuses_its_blocks_and_their_clips(db, settings, monkeypatch):
    cap, src, *_ = setup(db)
    cuts = []

    def fake_clip(raw, dst, a, b, *args, **kwargs):
        cuts.append((a, b))
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"clip")

    monkeypatch.setattr(process, "extract_clip", fake_clip)
    p = Processor(db.Session, settings)
    run = [Piece(60.0, 70.0, repeated=True), Piece(70.4, 80.0), Piece(80.4, 95.0)]
    first = p._save_block(cap, src, run, settings.data_dir / "capture/zortv/gone.mp4")
    again = p._save_block(cap, src, run, settings.data_dir / "capture/zortv/gone.mp4")
    other = p._save_block(cap, src, run[1:], settings.data_dir / "capture/zortv/gone.mp4")
    assert first == again != other
    assert cuts == [(60.0, 95.0), (70.4, 95.0)]  # the reused block keeps its clip
    with db.Session() as s:
        blocks = list(s.scalars(select(Block).order_by(Block.id)))
    assert [(b.id, b.pieces, b.method, b.clip_path is not None) for b in blocks] == [
        (first, 3, "repeat", True), (other, 2, "cuts", True)]
