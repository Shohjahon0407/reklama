"""EPG sync: iptv/channels/epg/get-days + get-items -> programmes."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tv.itv import ItvClient
from tv.settings import Settings
from tvdb.models import Programme, Source

log = logging.getLogger("tv.epg")


def _utc(ts: int) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc)


def day_label(day_timestamp: int) -> date:
    """get-days `timestamp` is midnight UTC of the local calendar date it stands for."""
    return _utc(day_timestamp).date()


def sync(Session: sessionmaker, client: ItvClient, source: Source, settings: Settings,
         now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(settings.tz).date()
    lo = today - timedelta(days=settings.epg.days_back)
    hi = today + timedelta(days=settings.epg.days_forward)
    days = [d for d in client.epg_days(source.external_id) if lo <= day_label(d["timestamp"]) <= hi]
    stats = {"days": 0, "new": 0, "updated": 0}
    for d in days:
        items = client.epg_items(source.external_id, d["timestamp"])
        stats["days"] += 1
        with Session.begin() as s:
            have = {p.guide_id: p for p in s.scalars(
                select(Programme).where(Programme.source_id == source.id,
                                        Programme.guide_id.in_([i["guideId"] for i in items if "guideId" in i])))}
            for it in items:
                ts = it.get("timestamp") or {}
                if "guideId" not in it or not ts.get("startAt") or not ts.get("endAt"):
                    continue
                p = have.get(it["guideId"])
                if p is None:
                    p = Programme(source_id=source.id, guide_id=it["guideId"])
                    s.add(p)
                    stats["new"] += 1
                else:
                    stats["updated"] += 1
                p.title = it.get("programTitle")
                p.start_at = _utc(ts["startAt"])
                p.end_at = _utc(ts["endAt"])
                p.duration_sec = it.get("programDuration")
                p.is_archive = it.get("isArchive")
                p.age_limit = it.get("ageLimit")
                p.description = it.get("description")
                p.fetched_at = now
    log.info("%s: EPG %s day(s), %s new, %s updated programmes", source.username, stats["days"], stats["new"],
             stats["updated"])
    return stats


def programme_at(Session: sessionmaker, source_id: int, at: datetime) -> tuple[str | None, str | None]:
    """(title of the programme on air at `at`, title of the one after it)."""
    with Session() as s:
        cur = s.scalars(select(Programme).where(Programme.source_id == source_id, Programme.start_at <= at,
                                                Programme.end_at > at).limit(1)).first()
        nxt = s.scalars(select(Programme).where(Programme.source_id == source_id, Programme.start_at > at)
                        .order_by(Programme.start_at).limit(1)).first()
        return (cur.title if cur else None, nxt.title if nxt else None)
