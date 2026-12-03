"""TV page (door 2): progress, blocks with clips, spots, hour share; media limited to blocks/ and clips/."""

import json
import re
import sqlite3
from datetime import datetime, timezone

import pytest

from builder import ITEM_PROC
from panel.data import system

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
    assert '<video id="spot-video-7" src="/tv/media/clips/7.mp4"' in html and 'poster="/tv/media/clips/7.jpg"' in html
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
    assert "Tekshiruv kerak · 1" in html and "FINANCE_01 (1)" in html and "«yillik 24% kredit»" in html
    assert "Qonun buzilishi aniqlandi" not in html and "xavf: o&#39;rta" not in html
    assert 'class="chip medium" href="#spot-7"' in html and "Kredit Bank #7" in html
    assert 'Kredit Bank <span class="muted">(1)</span>' in html  # top advertisers line
    assert "Roliklar (0 / 1)" in client.get("/tv?day=2026-12-02&view=promo").text
    assert "Roliklar (1 / 1)" in client.get("/tv?day=2026-12-02&view=ads").text
    assert client.get("/tv?day=2026-12-02&view=bogus").status_code == 200


def test_tv_page_marks_channel_promos(client, door2, fx):
    add_tv_analysis(fx, door2, risk="none", is_ad=0, advertiser=None, rule=None)
    html = client.get("/tv?day=2026-12-02").text
    assert "reklama emas" in html and "Rolik #7" in html and "Qonun buzilishi aniqlandi" not in html
    assert "Roliklar (1 / 1)" in client.get("/tv?day=2026-12-02&view=promo").text


def test_tv_confirmed_view_requires_confirmed_signal(client, door2, fx):
    add_tv_analysis(fx, door2, risk="medium")
    url = "/tv?day=2026-12-02&view=confirmed"
    assert 'id="spot-7"' not in client.get(url).text
    assert 'id="spot-7"' in client.get("/tv?day=2026-12-02&view=risk").text
    with sqlite3.connect(fx.core_db) as con:
        con.execute("UPDATE violations SET confirmed = 1 WHERE analysis_id IN "
                    "(SELECT id FROM analyses WHERE gate = 'tv')")
    html = client.get(url).text
    assert 'id="spot-7"' in html
    assert "Qonun buzilishi aniqlandi" in html
    assert 'id="spot-7"' not in client.get("/tv?day=2026-12-02&view=risk").text
    assert 'href="/tv?day=2026-12-02&amp;view=confirmed' in html


def test_home_activity_counts_each_running_item_in_its_gate(client, door2, fx, monkeypatch):
    from panel.data import activity

    monkeypatch.setattr(activity.timefmt, "utcnow", lambda: fx.now)
    running_locks = {".yadro-tv.lock", ".yadro.lock"}
    monkeypatch.setattr(system, "lock_holder",
                        lambda path: system.LockInfo(checked=True, pid=42 if path.name in running_locks else None))
    with sqlite3.connect(door2 / "door2.db") as con:
        for item in ("tv-running", "tv-review", "tv-stale"):
            _insert(con, "items", {"id": item, "external_ref": item, "gate": "tv", "analysis_status": "processing"})
    with sqlite3.connect(fx.core_db) as con:
        for gate, item, trigger, minutes_ago in (
            ("tv", "tv-running", "queue", 2),
            ("tv", "tv-running", "queue", 1),
            ("tv", "tv-review", "eval", 1),
            ("tv", "tv-stale", "queue", 31),
            ("telegram", ITEM_PROC, "queue", 1),
        ):
            _insert(con, "analyses", {"gate": gate, "item_id": item, "trigger": trigger,
                                      "status": "running", "started_at": fx.t(minutes_ago)})

    activity_response = client.get("/api/home-activity")
    assert activity_response.json() == {"tv": 1, "telegram": 1}
    assert activity_response.headers["cache-control"] == "no-store"
    assert client.get("/").text.count(" data-active") == 2

    running_locks.remove(".yadro.lock")
    assert client.get("/api/home-activity").json() == {"tv": 1, "telegram": 0}
    (door2 / "door2.db").unlink()
    assert client.get("/api/home-activity").json() == {"tv": None, "telegram": 0}


def add_frame_evidence(fx, quote="yillik 24% kredit"):
    """Puts the quote of creative 7's violation on a frame (with its stored jpg) and adds a transcript."""
    sha = "ab" * 32
    frame = fx.core_dir / "frames" / sha / "2.jpg"
    frame.parent.mkdir(parents=True, exist_ok=True)
    frame.write_bytes(b"\xff\xd8\xff\xe0frame")
    src = f"video_frame:{sha[:12]}#2"
    con = sqlite3.connect(fx.core_db)
    aid = con.execute("SELECT id FROM analyses WHERE item_id = 'tv-item-7'").fetchone()[0]
    eid = _insert(con, "extractions", {"media_sha256": sha, "kind": "video_frame", "frame_index": 2, "status": "ok",
                                       "meta": json.dumps({"time_sec": 12.5, "file": f"frames/{sha}/2.jpg"})})
    _insert(con, "chunks", {"analysis_id": aid, "ord": 0, "source_id": f"video_audio:{sha[:12]}",
                            "kind": "video_audio", "text": "Eng arzon kredit faqat bizda"})
    _insert(con, "chunks", {"analysis_id": aid, "ord": 1, "source_id": src, "kind": "video_frame", "frame_index": 2,
                            "text": f"Kredit: {quote} oylik to'lov", "extraction_id": eid})
    con.execute("""UPDATE violations SET matched_source = ?, evidence_source = ?, match_method = 'exact',
                   match_start = 8, match_end = ?, matched_text = ?, explanation = 'To''liq qiymati aytilmagan.',
                   source_refs = ?, fine_ref = 'reklama_qonuni/modda_047', confidence = 0.8 WHERE analysis_id = ?""",
                (src, src, 8 + len(quote), quote, json.dumps(["reklama_qonuni/modda_043"]), aid))
    con.commit()
    con.close()
    return eid


def test_tv_spot_card_shows_where_which_rule_was_broken(client, door2, fx):
    add_tv_analysis(fx, door2, risk="medium")
    eid = add_frame_evidence(fx)
    html = client.get("/tv?day=2026-12-02").text
    assert "kadr #2" in html and "0:12 ▶" in html and 'data-seek="12.5" data-video="spot-video-7"' in html
    assert f'src="/tv/frame/{eid}"' in html
    assert 'Kredit: <mark class="ev">yillik 24% kredit</mark> oylik to&#39;lov' in html
    assert "Moliyaviy xizmat reklamasida" in html  # the rule's title, from the knowledge base
    assert "Reklama to‘g‘risidagi qonun, 43-modda" in html and "To&#39;liq qiymati" in html
    card = html.split('id="spot-7">', 1)[1].split('</article>', 1)[0]
    preview, details = card.split('<details class="tv-spot-details">', 1)
    assert "43-modda" in preview and "Moliyaviy xizmat reklamasida" in preview
    assert "To&#39;liq qiymati" not in preview and "Eng arzon kredit" not in preview
    assert "<summary>Tafsilotlar</summary>" in details and "To&#39;liq qiymati" in details
    assert "ishonch 80%" not in card
    assert "Eng arzon kredit faqat bizda" in html  # transcript among the evidence
    r = client.get(f"/tv/frame/{eid}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and "sandbox" in r.headers[
        "content-security-policy"]
    assert client.get("/tv/frame/999999").status_code == 404


def test_tv_frame_route_never_leaves_the_frames_dir(client, door2, fx):
    add_tv_analysis(fx, door2, risk="medium")
    eid = add_frame_evidence(fx)
    con = sqlite3.connect(fx.core_db)
    con.execute("UPDATE extractions SET meta = ? WHERE id = ?", (json.dumps({"file": "frames/../core.db"}), eid))
    con.commit()
    con.close()
    assert client.get(f"/tv/frame/{eid}").status_code == 404


def test_tv_filters_by_risk_rule_category_and_text(client, door2, fx):
    add_tv_analysis(fx, door2, risk="medium")
    day = "/tv?day=2026-12-02"
    for query, shown in (("risk=medium", 1), ("risk=high", 0), ("rule=FINANCE_01", 1), ("rule=GAMBLING_01", 0),
                         ("category=FINANCE", 1), ("category=MEDICINE", 0), ("q=kredit+bank", 1), ("q=%237", 1),
                         ("q=%2378", 0), ("view=risk&risk=medium", 1), ("view=promo&rule=FINANCE_01", 0)):
        assert f"Roliklar ({shown} / 1)" in client.get(f"{day}&{query}").text, query
    html = client.get(day).text
    assert 'Xavf darajasi' not in html and '<option value="FINANCE_01">FINANCE_01 (1)' in html
    assert '<option value="FINANCE">FINANCE (1)</option>' in html and "Filtrni tozalash" not in html


def test_assets_carry_a_version_so_browsers_reload_them(client):
    html = client.get("/tv").text
    assert re.search(r'/static/panel\.js\?v=[0-9a-f]+"', html) and re.search(r'/static/panel\.css\?v=[0-9a-f]+"', html)


def add_second_channel(door2_root):
    """Sevimli TV: spot 7 aired there too, spot 8 only there."""
    m = tvdb_models
    Session = tvdb_session.make_session_factory(tvdb_session.make_engine(f"sqlite:///{door2_root / 'door2.db'}"))
    with Session.begin() as s:
        src = m.Source(platform="itv", username="sevimli", title="Sevimli TV HD", external_id=73, stage=2)
        s.add(src)
        s.flush()
        cap = m.Capture(source_id=src.id, start_at=HOUR, end_at=HOUR.replace(minute=10), status="ok", mode="live",
                        processed_at=HOUR)
        s.add(cap)
        s.flush()
        blk = m.Block(capture_id=cap.id, source_id=src.id, start_at=HOUR.replace(minute=3),
                      end_at=HOUR.replace(minute=4), pieces=2, repeated_pieces=1, method="repeat")
        s.add(blk)
        s.add(m.Creative(id=8, fingerprint=b"\0" * 8, duration_sec=15.0, airings_count=1, channels_count=1))
        s.flush()
        s.add_all([m.Airing(creative_id=7, source_id=src.id, capture_id=cap.id, block_id=blk.id,
                            start_at=HOUR.replace(minute=3), end_at=HOUR.replace(minute=3, second=20)),
                   m.Airing(creative_id=8, source_id=src.id, capture_id=cap.id, block_id=blk.id,
                            start_at=HOUR.replace(minute=3, second=20), end_at=HOUR.replace(minute=3, second=35))])


def test_tv_page_compares_channels_and_scopes_to_one(client, door2):
    add_second_channel(door2)
    html = client.get("/tv?day=2026-12-02").text
    assert "Kanallar bo'yicha" in html and "Roliklar (2)" in html
    assert 'href="/tv?day=2026-12-02&amp;channel=sevimli"><strong>Sevimli TV HD</strong>' in html
    assert '<option value="sevimli">Sevimli TV HD (2)</option>' in html
    assert '<option value="zortv">ZO&#39;R TV HD (1)</option>' in html
    # spot 7 aired on both channels: its card names each with its own times
    assert "<strong>Sevimli TV HD</strong> ×1 — 21:03; <strong>ZO&#39;R TV HD</strong> ×1 — 21:14" in html

    scoped = client.get("/tv?day=2026-12-02&channel=sevimli").text
    assert "Roliklar (2)" in scoped and '<option value="sevimli" selected>' in scoped
    assert "21:14:00" not in scoped and "23.5%" not in scoped  # ZO'R TV's block and hour are out of scope
    assert '<input type="hidden" name="channel" value="sevimli">' in scoped  # the filters keep the scope
    zortv = client.get("/tv?day=2026-12-02&channel=zortv").text
    assert "Roliklar (1)" in zortv and 'id="spot-8"' not in zortv and "21:14:00" in zortv
    assert "Roliklar (2)" in client.get("/tv?day=2026-12-02&channel=nope").text  # unknown channel: no scope
    r = client.get("/partials/tv-progress?day=2026-12-02&channel=sevimli")
    assert r.status_code == 200 and 'hx-get="/partials/tv-progress?day=2026-12-02&amp;channel=sevimli"' in r.text
