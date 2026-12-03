"""End to end on synthetic broadcasts made with ffmpeg: programme, then an ad break (spots separated by a
short black + silent gap), then programme again. Spot A airs in all three recordings, B twice."""

import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from tv import hour_load
from tv.process import Piece, Processor, blocks_of, pieces_of
from tv.store import sync_sources
from tv.settings import Channel
from tvdb.models import AdWindow, Airing, Block, Capture, Creative, HourLoad, Item, Media, Snapshot, Source

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")

# distinct tonal spots (chromaprint needs pitch content) and unique noise programmes
SPOTS = {
    "A": ("red", "0.4*sin(2*PI*(300+200*sin(2*PI*0.7*t))*t)+0.2*sin(2*PI*(900+300*sin(2*PI*0.23*t))*t)", 8),
    "B": ("green", "0.4*sin(2*PI*(500+150*sin(2*PI*1.3*t))*t)+0.2*sin(2*PI*(1400+200*sin(2*PI*0.5*t))*t)", 7),
    "C": ("yellow", "0.4*sin(2*PI*(220+90*sin(2*PI*2.1*t))*t)+0.3*sin(2*PI*(660+400*sin(2*PI*0.17*t))*t)", 9),
    "D": ("purple", "0.5*sin(2*PI*(800+350*sin(2*PI*0.9*t))*t)+0.2*sin(2*PI*(350+60*sin(2*PI*3.1*t))*t)", 6),
}
GAP = 0.4
PROG = 40


def ff(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def segment(cache: Path, key: str, video: str, audio: str, dur: float) -> Path:
    out = cache / f"{key}.mp4"
    if not out.exists():
        sep = ":" if "=" in video else "="
        ff("-f", "lavfi", "-i", f"{video}{sep}s=320x240:r=25:d={dur}", "-f", "lavfi", "-i", f"{audio}",
           "-t", str(dur), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-ar", "44100", "-ac", "1", str(out))
    return out


def spot(cache, name):
    colour, expr, dur = SPOTS[name]
    return segment(cache, f"spot_{name}", f"color=c={colour}", f"aevalsrc={expr}:s=44100:d={dur}", dur)


def prog(cache, seed):
    return segment(cache, f"prog_{seed}", "testsrc2", f"anoisesrc=d={PROG}:c=brown:a=0.3:s=44100:seed={seed}", PROG)


def gap(cache):
    return segment(cache, "gap", "color=c=black", f"anullsrc=r=44100:cl=mono:d={GAP}", GAP)


def broadcast(cache: Path, out: Path, parts: list[Path]) -> Path:
    lst = cache / f"{out.stem}.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    out.parent.mkdir(parents=True, exist_ok=True)
    ff("-f", "concat", "-safe", "0", "-i", str(lst), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
       "-c:a", "aac", "-ar", "44100", "-ac", "1", str(out))
    return out


def recording(cache, out, prog_seeds, spots):
    parts = [prog(cache, prog_seeds[0])]
    for s in spots:
        parts += [gap(cache), spot(cache, s)]
    parts += [gap(cache), prog(cache, prog_seeds[1])]
    return broadcast(cache, out, parts)


@pytest.fixture(scope="module")
def cache(tmp_path_factory):
    return tmp_path_factory.mktemp("media")


T0 = datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc)  # 19:00 Tashkent


def add_capture(db, settings, cache, name, start, seeds, spots, window_kind=None) -> int:
    rel = Path("capture/zortv") / f"{name}.mp4"
    recording(cache, settings.data_dir / rel, seeds, spots)
    dur = PROG * 2 + sum(SPOTS[s][2] + GAP for s in spots) + GAP
    with db.Session.begin() as s:
        src = s.scalars(select(Source).where(Source.username == "zortv")).one()
        wid = None
        if window_kind:
            w = AdWindow(source_id=src.id, start_at=start, end_at=start + timedelta(seconds=dur), kind=window_kind,
                         status="captured")
            s.add(w)
            s.flush()
            wid = w.id
        c = Capture(source_id=src.id, window_id=wid, start_at=start, end_at=start + timedelta(seconds=dur),
                    status="ok", path=str(rel))
        s.add(c)
        s.flush()
        return c.id


def creatives(db):
    with db.Session() as s:
        return {round(c.duration_sec): c for c in s.scalars(select(Creative))}


def test_pieces_and_blocks_logic():
    # cuts at spot gaps; a repeated stretch whose edges sit 0.7 s off the cuts must not create slivers
    pieces = pieces_of(100, [40.2, 48.6, 56.0, 65.4], [(39.5, 49.3)], 0.6)
    assert [(round(p.start, 1), round(p.end, 1), p.repeated) for p in pieces] == [
        (0, 40.2, False), (40.2, 48.6, True), (48.6, 56.0, False), (56.0, 65.4, False), (65.4, 100, False)]
    assert [len(b) for b in blocks_of(pieces, 4, 30, 3)] == [3]
    lone = [Piece(0, 50), Piece(50, 58), Piece(58, 120)]
    assert blocks_of(lone, 4, 30, 3) == []  # one unrepeated ad-length piece is not a break


def test_two_recordings_then_a_third_after_raw_deletion(db, settings, cache):
    sync_sources(db.Session, [Channel(channel_id=74, slug="zortv", title="ZO'R TV HD", enabled=True)])
    c1 = add_capture(db, settings, cache, "r1", T0, (1, 2), ["A", "B", "C"])
    c2 = add_capture(db, settings, cache, "r2", T0 + timedelta(hours=1), (3, 4), ["A", "D"])
    now = T0 + timedelta(days=1)
    stats = Processor(db.Session, settings).run(now)
    assert stats["captures"] == 2 and stats["blocks"] == 2 and stats["errors"] == 0
    assert stats["new_creatives"] == 4 and stats["raw_deleted"] == 2
    assert not list((settings.data_dir / "capture").rglob("*.mp4"))  # raw recordings are gone

    cr = creatives(db)
    assert sorted(cr) == [6, 7, 8, 9]  # D, B, A, C (+ half gaps)
    a = cr[8]
    assert a.airings_count == 2 and a.channels_count == 1 and not a.seen_once
    assert cr[7].seen_once and cr[9].seen_once and cr[6].seen_once
    with db.Session() as s:
        starts = sorted((x.capture_id, (x.start_at - T0).total_seconds())
                        for x in s.scalars(select(Airing).where(Airing.creative_id == a.id)))
        assert starts[0][0] == c1 and abs(starts[0][1] - (PROG + GAP / 2)) < 1.0
        assert starts[1][0] == c2 and abs(starts[1][1] - 3600 - (PROG + GAP / 2)) < 1.0
        blocks = sorted((b.pieces, b.repeated_pieces, b.method) for b in s.scalars(select(Block)))
        assert blocks == [(2, 1, "repeat"), (3, 1, "repeat")]
        assert all((settings.data_dir / b.clip_path).exists() for b in s.scalars(select(Block)))
        items = list(s.scalars(select(Item)))
        assert len(items) == 4 and {i.analysis_status for i in items} == {"pending"} and {i.gate for i in items} == {"tv"}
        item_a = s.get(Item, a.item_id)
        assert item_a.raw_meta["airings_count"] == 2 and item_a.raw_meta["channels"][0]["slug"] == "zortv"
        assert item_a.external_ref == f"creative:{a.id}" and item_a.text == ""
        media = s.scalars(select(Media).where(Media.item_id == a.item_id)).one()
        assert media.type == "video" and (settings.data_dir / media.local_path).exists() and media.sha256
        assert s.scalars(select(Snapshot).where(Snapshot.item_id == a.item_id)).one().version == 1

    assert Processor(db.Session, settings).run(now)["captures"] == 0  # nothing new: idempotent

    # a later recording: A again and B again. Raw files of r1/r2 are deleted; only chromaprints remain.
    add_capture(db, settings, cache, "r3", T0 + timedelta(hours=3), (5, 6), ["B", "A", "C"])
    stats = Processor(db.Session, settings).run(now)
    assert stats["new_creatives"] == 0 and stats["blocks"] == 1
    cr = creatives(db)
    assert cr[8].airings_count == 3 and cr[7].airings_count == 2 and not cr[7].seen_once
    assert cr[9].airings_count == 2 and cr[6].airings_count == 1 and cr[6].seen_once
    with db.Session() as s:
        assert s.get(Item, cr[8].item_id).raw_meta["airings_count"] == 3
        assert len(list(s.scalars(select(Snapshot)))) == 4  # airings changed, clips did not: no new version


def test_full_hour_share(db, settings):
    sync_sources(db.Session, [Channel(channel_id=74, slug="zortv", title="ZO'R TV HD", enabled=True)])
    h = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)  # 21:00 Tashkent
    with db.Session.begin() as s:
        src = s.scalars(select(Source)).one()
        w = AdWindow(source_id=src.id, start_at=h, end_at=h + timedelta(hours=1), kind="full_hour", status="processed")
        s.add(w)
        s.flush()
        cap = Capture(source_id=src.id, window_id=w.id, start_at=h - timedelta(seconds=30),
                      end_at=h + timedelta(hours=1, seconds=30), status="ok", processed_at=h)
        s.add(cap)
        s.flush()
        for m0, secs in ((10, 240), (35, 300), (59, 120)):  # the last one runs 60 s past 22:00
            b0 = h + timedelta(minutes=m0)
            s.add(Block(capture_id=cap.id, source_id=src.id, start_at=b0, end_at=b0 + timedelta(seconds=secs),
                        method="cuts"))
    rows = hour_load.compute(db.Session, settings)
    assert len(rows) == 1
    r = rows[0]
    assert r.hour_start == h and r.ad_seconds == 600 and r.pct == pytest.approx(16.67) and r.blocks == 3
    assert r.covered_seconds == 3600
    hour_load.compute(db.Session, settings)
    with db.Session() as s:
        assert len(list(s.scalars(select(HourLoad)))) == 1
