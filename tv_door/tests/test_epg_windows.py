from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from tv import epg, windows
from tv.itv import ItvClient, Tokens
from tv.settings import Channel, ManualWindow
from tv.store import active_sources, sync_sources
from tvdb.models import AdWindow, Programme

TZ = timezone(timedelta(hours=5))
# 2026-12-02 local: three programmes, the shape get-items returned on 2026-12-03.
DAY_TS = 1796169600


def prog(gid, title, h0, m0, h1, m1, day=2):
    a = datetime(2026, 12, day, h0, m0, tzinfo=TZ)
    b = datetime(2026, 12, day if h1 >= h0 else day + 1, h1, m1, tzinfo=TZ)
    return {"guideId": gid, "programTitle": title, "programDuration": int((b - a).total_seconds()),
            "isArchive": True, "startTime": f"{h0:02}:{m0:02}",
            "timestamp": {"startAt": int(a.timestamp()), "endAt": int(b.timestamp())},
            "ageLimit": 0, "description": "", "isAvailable": True}


ITEMS = [prog(1, "Kinofilm:", 0, 0, 19, 0), prog(2, "Yangiliklar", 19, 0, 19, 30),
         prog(3, "O'zbek kino:", 19, 30, 21, 5), prog(4, "Kulgi konsert!", 21, 5, 23, 0)]


def handler(req: httpx.Request):
    if req.url.path.endswith("get-days"):
        return httpx.Response(200, json={"code": 200, "data": [{"dateGroup": DAY_TS - 18000, "timestamp": DAY_TS},
                                                               {"dateGroup": 1, "timestamp": 1000}]})
    assert req.url.params["timestamp"] == str(DAY_TS) and req.url.params["timeDifference"] == "18000"
    return httpx.Response(200, json={"code": 200, "data": ITEMS})


def setup(db):
    sync_sources(db.Session, [Channel(channel_id=74, slug="zortv", title="ZO'R TV HD", enabled=True),
                              Channel(channel_id=73, slug="sevimli", title="Sevimli", enabled=False)])
    return active_sources(db.Session)


def test_sources_follow_channels_yaml(db):
    srcs = setup(db)
    assert [(s.username, s.external_id, s.tier) for s in srcs] == [("zortv", 74, "high")]
    sync_sources(db.Session, [])
    assert active_sources(db.Session) == []  # removed from the file: deactivated, not deleted


def test_epg_sync_is_idempotent(db, settings):
    src = setup(db)[0]
    client = ItvClient(settings, tokens=Tokens(None, None, None, None), transport=httpx.MockTransport(handler),
                       sleep=lambda s: None)
    now = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
    assert epg.sync(db.Session, client, src, settings, now) == {"days": 1, "new": 4, "updated": 0}
    assert epg.sync(db.Session, client, src, settings, now)["updated"] == 4
    with db.Session() as s:
        p = s.scalars(select(Programme).where(Programme.guide_id == 3)).one()
    assert p.start_at == datetime(2026, 12, 2, 14, 30, tzinfo=timezone.utc) and p.title == "O'zbek kino:"
    assert epg.programme_at(db.Session, src.id, datetime(2026, 12, 2, 14, 31, tzinfo=timezone.utc)) == (
        "O'zbek kino:", "Kulgi konsert!")


def test_boundary_windows_merge_and_manual_full_hour(db, settings):
    src = setup(db)[0]
    client = ItvClient(settings, tokens=Tokens(None, None, None, None), transport=httpx.MockTransport(handler),
                       sleep=lambda s: None)
    now = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
    epg.sync(db.Session, client, src, settings, now)
    manual = [ManualWindow(channel="zortv", date=date(2026, 12, 2), start="21:00", end="22:00", kind="full_hour"),
              ManualWindow(channel="zortv", date=date(2026, 12, 2), start="23:50", end="00:10")]
    stats = windows.plan(db.Session, settings, [src], manual, now=now)
    assert stats == {"epg": 3, "manual": 1, "full_hour": 1, "expired": 0}
    with db.Session() as s:
        rows = {(w.kind, w.start_at.astimezone(TZ).strftime("%d %H:%M"), w.end_at.astimezone(TZ).strftime("%d %H:%M"))
                for w in s.scalars(select(AdWindow))}
    # boundaries 00:00, 19:00, 19:30 (+-4 min); 21:05 lies inside the full hour, so no EPG window there
    assert rows == {("epg", "01 23:56", "02 00:04"), ("epg", "02 18:56", "02 19:04"), ("epg", "02 19:26", "02 19:34"),
                    ("full_hour", "02 21:00", "02 22:00"), ("manual", "02 23:50", "03 00:10")}
    assert windows.plan(db.Session, settings, [src], manual, now=now) == {"epg": 0, "manual": 0, "full_hour": 0,
                                                                         "expired": 0}
    ready = windows.pending(db.Session, settings, now=now, day=date(2026, 12, 2))
    assert [w.kind for w in ready] == ["epg", "epg", "full_hour", "manual"]


def test_windows_wait_for_the_archive_and_expire(db, settings):
    src = setup(db)[0]
    with db.Session.begin() as s:
        s.add(Programme(source_id=src.id, guide_id=9, title="x", start_at=datetime(2026, 12, 3, 8, 50, tzinfo=timezone.utc),
                        end_at=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)))
        s.add(AdWindow(source_id=src.id, start_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
                       end_at=datetime(2026, 11, 20, 0, 8, tzinfo=timezone.utc), kind="epg"))
    now = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
    stats = windows.plan(db.Session, settings, [src], [], now=now)
    assert stats["epg"] == 0 and stats["expired"] == 1  # 08:46-08:54 UTC is not archived yet; Nov 20 left it
    stats = windows.plan(db.Session, settings, [src], [], now=now + timedelta(minutes=30))
    assert stats["epg"] == 1
