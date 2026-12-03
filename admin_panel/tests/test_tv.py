"""TV page (door 2): progress, blocks with clips, spots, hour share; media limited to blocks/ and clips/."""

from datetime import datetime, timezone

import pytest

tvdb_models = pytest.importorskip("tvdb.models")
tvdb_session = pytest.importorskip("tvdb.session")

HOUR = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)  # 21:00 Tashkent


@pytest.fixture
def door2(fx):
    m = tvdb_models
    root = fx.door_dir.parent / "door2_data"
    root.mkdir(parents=True, exist_ok=True)
    url = f"sqlite:///{root / 'door2.db'}"
    tvdb_session.upgrade_db(url)
    Session = tvdb_session.make_session_factory(tvdb_session.make_engine(url))
    for rel, data in (("clips/7.mp4", b"\0\0\0\x18ftypmp42"), ("clips/7.jpg", b"\xff\xd8\xff"),
                      ("blocks/zortv/2026-12-02/211400-1.mp4", b"\0\0\0\x18ftypmp42"),
                      ("capture/zortv/2026-12-02/205930-2.mp4.ts", b"G" * 188 * 100),
                      ("capture/zortv/2026-12-02/220000-3.mp4", b"\0\0\0\x18ftypmp42" + b"\0" * 1000)):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    with Session.begin() as s:
        src = m.Source(platform="itv", username="zortv", title="ZO'R TV HD", external_id=74, stage=1)
        s.add(src)
        s.flush()
        w = m.AdWindow(source_id=src.id, start_at=HOUR, end_at=HOUR.replace(hour=17), kind="full_hour",
                       status="processed")
        w2 = m.AdWindow(source_id=src.id, start_at=HOUR.replace(minute=30), end_at=HOUR.replace(minute=38),
                        kind="epg", status="pending")
        s.add_all([w, w2])
        s.flush()
        cap = m.Capture(window_id=w.id, source_id=src.id, start_at=HOUR, end_at=HOUR.replace(hour=17), status="ok",
                        processed_at=HOUR, raw_deleted_at=HOUR)
        s.add(cap)
        s.add(m.Capture(window_id=w.id, source_id=src.id, start_at=HOUR.replace(hour=17), end_at=HOUR.replace(hour=18),
                        status="ok", mode="archive", path="capture/zortv/2026-12-02/220000-3.mp4", duration_sec=3600))
        s.flush()
        blk = m.Block(capture_id=cap.id, source_id=src.id, start_at=HOUR.replace(minute=14),
                      end_at=HOUR.replace(minute=15), pieces=3, repeated_pieces=2, method="repeat",
                      clip_path="blocks/zortv/2026-12-02/211400-1.mp4")
        s.add(blk)
        s.flush()
        s.add(m.Creative(id=7, fingerprint=b"\0" * 8, duration_sec=20.0, airings_count=5, channels_count=2,
                         clip_path="clips/7.mp4", thumb_path="clips/7.jpg"))
        s.flush()
        s.add(m.Airing(creative_id=7, source_id=src.id, capture_id=cap.id, block_id=blk.id,
                       start_at=HOUR.replace(minute=14), end_at=HOUR.replace(minute=14, second=20)))
        s.add(m.HourLoad(source_id=src.id, hour_start=HOUR, ad_seconds=846, covered_seconds=3600, pct=23.5, blocks=4))
        s.add(m.Programme(source_id=src.id, guide_id=1, title="Kinofilm", start_at=HOUR.replace(minute=5),
                          end_at=HOUR.replace(hour=17)))
    return root


def test_tv_page_shows_progress_blocks_spots_and_hour_share(client, door2):
    r = client.get("/tv?day=2026-12-02")
    assert r.status_code == 200
    html = r.text
    assert "TV reklama" in html and "ZO&#39;R TV HD" in html
    assert "1 <span>/ 2</span>" in html  # one of the day's two windows done
    assert "205930-2.mp4.ts" in html  # a recording in progress
    assert "21:14:00" in html and "Kinofilm" in html and 'href="#spot-7"' in html
    assert 'data-play="/tv/media/blocks/zortv/2026-12-02/211400-1.mp4"' in html
    assert 'data-play="/tv/media/clips/7.mp4"' in html and 'src="/tv/media/clips/7.jpg"' in html
    assert "jami 5, 2 kanal" in html and "tahlil kutilmoqda" in html  # no core analysis yet
    assert "23.5%" in html and "tekshiruv kerak" in html
    assert '<dialog id="tv-player"' in html and "<video controls" in html


def test_tv_progress_partial_refreshes_itself(client, door2):
    r = client.get("/partials/tv-progress?day=2026-12-02")
    assert r.status_code == 200 and 'hx-trigger="every 5s"' in r.text and "<html" not in r.text


def test_tv_media_serves_only_clips_and_blocks(client, door2):
    assert client.get("/tv/media/clips/7.mp4").status_code == 200
    assert client.get("/tv/media/blocks/zortv/2026-12-02/211400-1.mp4").headers["content-type"] == "video/mp4"
    for bad in ("/tv/media/capture/zortv/2026-12-02/205930-2.mp4.ts", "/tv/media/door2.db",
                "/tv/media/clips/../door2.db", "/tv/media/clips"):
        assert client.get(bad).status_code == 404


def test_tv_page_without_door2(client):
    r = client.get("/tv")
    assert r.status_code == 200 and "TV ma&#39;lumotlari hali yo&#39;q" in r.text


def test_tv_page_plays_finished_raw_recordings_with_range(client, door2):
    rel = "capture/zortv/2026-12-02/220000-3.mp4"
    html = client.get("/tv?day=2026-12-02").text
    assert "Xom yozuvlar (1)" in html and f'data-play="/tv/media/{rel}"' in html
    r = client.get(f"/tv/media/{rel}", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.content) == 100 and r.headers["content-type"] == "video/mp4"


def _insert(con, table, values):
    """Insert a row, giving NOT NULL columns without defaults a neutral value."""
    for _, name, kind, notnull, default, pk in con.execute(f"PRAGMA table_info({table})"):
        if notnull and default is None and not pk and name not in values:
            values[name] = 0 if kind.upper() in ("INTEGER", "REAL", "FLOAT", "BOOLEAN") else ""
    cur = con.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                      tuple(values.values()))
    return cur.lastrowid


def add_tv_analysis(fx, door2_root, *, risk, is_ad=1, advertiser="Kredit Bank", rule="FINANCE_01"):
    """Links creative 7 to an item and gives it a done tv analysis (plus one violation) in core.db."""
    import json
    import sqlite3
    with sqlite3.connect(door2_root / "door2.db") as con:
        con.execute("UPDATE creatives SET item_id = 'tv-item-7' WHERE id = 7")
    con = sqlite3.connect(fx.core_db)
    aid = _insert(con, "analyses", {
        "item_id": "tv-item-7", "gate": "tv", "status": "done", "is_ad": is_ad, "risk_level": risk,
        "advertiser_guess": advertiser, "categories": json.dumps(["FINANCE"]),
        "summary_uz": "Kredit shartlari ko'rsatilmagan.", "started_at": "2026-12-02 17:00:00",
        "finished_at": "2026-12-02 17:01:00"})
    if rule:
        _insert(con, "violations", {"analysis_id": aid, "rule_id": rule, "severity": "medium",
                                    "verified_evidence": 1, "evidence_quote": "yillik 24% kredit"})
    con.commit()
    con.close()


def test_tv_page_puts_risky_spots_first_with_their_rules(client, door2, fx):
    add_tv_analysis(fx, door2, risk="medium")
    html = client.get("/tv?day=2026-12-02").text
    assert "Tekshiruv kerak (1)" in html and "FINANCE_01 ×1" in html and "«yillik 24% kredit»" in html
    assert "xavf: o&#39;rta" in html and 'class="chip medium" href="#spot-7"' in html and "Kredit Bank #7" in html
    assert 'Kredit Bank <span class="muted">(1)</span>' in html  # top advertisers line
    assert "Roliklar (0 / 1)" in client.get("/tv?day=2026-12-02&view=promo").text
    assert "Roliklar (1 / 1)" in client.get("/tv?day=2026-12-02&view=ads").text
    assert client.get("/tv?day=2026-12-02&view=bogus").status_code == 200


def test_tv_page_marks_channel_promos(client, door2, fx):
    add_tv_analysis(fx, door2, risk="none", is_ad=0, advertiser=None, rule=None)
    html = client.get("/tv?day=2026-12-02").text
    assert "reklama emas" in html and "Tekshiruv kerak (" not in html and "aniqlanmadi" in html
    assert "Roliklar (1 / 1)" in client.get("/tv?day=2026-12-02&view=promo").text
