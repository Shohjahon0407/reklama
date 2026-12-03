"""Which parts of the broadcast are recorded at all: EPG boundaries +- pad, plus hand-written windows."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tv.settings import ManualWindow, Settings
from tvdb.models import AdWindow, Programme, Source

log = logging.getLogger("tv.windows")


def merge(spans: list[tuple[datetime, datetime]], gap_sec: float) -> list[tuple[datetime, datetime]]:
    out: list[list[datetime]] = []
    for a, b in sorted(spans):
        if out and (a - out[-1][1]).total_seconds() <= gap_sec:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def boundary_spans(starts: list[datetime], pad_before: int, pad_after: int, gap_sec: float):
    return merge([(t - timedelta(seconds=pad_before), t + timedelta(seconds=pad_after)) for t in starts], gap_sec)


def manual_span(settings: Settings, w: ManualWindow) -> tuple[datetime, datetime]:
    a = settings.local_dt(w.date, w.start)
    b = settings.local_dt(w.date, w.end)
    if b <= a:  # past midnight
        b += timedelta(days=1)
    return a, b


def _contained(a: datetime, b: datetime, outer: list[tuple[datetime, datetime]]) -> bool:
    return any(oa <= a and b <= ob for oa, ob in outer)


def plan(Session: sessionmaker, settings: Settings, sources: list[Source], manual: list[ManualWindow],
         now: datetime | None = None, from_epg: bool = True, day: date | None = None) -> dict:
    """Creates AdWindow rows (idempotent). EPG windows are made only for spans that are already over and
    old enough to be in the archive, so they never change once written. `day` limits EPG windows to one
    local date. Windows that fell out of the archive while pending become `expired`."""
    now = now or datetime.now(timezone.utc)
    ready_before = now - timedelta(minutes=settings.windows.archive_delay_min)
    oldest = now - timedelta(days=settings.epg.days_back) + timedelta(hours=1)
    stats = {"epg": 0, "manual": 0, "full_hour": 0, "expired": 0}
    with Session.begin() as s:
        for src in sources:
            manual_spans = [manual_span(settings, w) for w in manual if w.channel == src.username]
            existing = {(w.start_at, w.end_at, w.kind) for w in s.scalars(
                select(AdWindow).where(AdWindow.source_id == src.id))}
            for w in manual:
                if w.channel != src.username:
                    continue
                a, b = manual_span(settings, w)
                if (a, b, w.kind) not in existing:
                    s.add(AdWindow(source_id=src.id, start_at=a, end_at=b, kind=w.kind, note=w.note))
                    existing.add((a, b, w.kind))
                    stats[w.kind] += 1
            if not from_epg:
                continue
            progs = list(s.scalars(select(Programme).where(Programme.source_id == src.id,
                                                           Programme.start_at >= oldest)
                                   .order_by(Programme.start_at)))
            if day is not None:
                lo = settings.local_dt(day, "00:00")
                progs = [p for p in progs if lo <= p.start_at < lo + timedelta(days=1)]
            spans = boundary_spans([p.start_at for p in progs], settings.windows.pad_before_sec,
                                   settings.windows.pad_after_sec, settings.windows.merge_gap_sec)
            for a, b in spans:
                if b > ready_before or a < oldest:
                    continue
                if _contained(a, b, manual_spans) or (a, b, "epg") in existing:
                    continue
                s.add(AdWindow(source_id=src.id, start_at=a, end_at=b, kind="epg"))
                existing.add((a, b, "epg"))
                stats["epg"] += 1
        for w in s.scalars(select(AdWindow).where(AdWindow.status == "pending", AdWindow.start_at < oldest)):
            w.status = "expired"
            stats["expired"] += 1
    log.info("windows: %s", stats)
    return stats


def pending(Session: sessionmaker, settings: Settings, now: datetime | None = None, source_id: int | None = None,
            day: date | None = None, limit: int | None = None, kind: str | None = None) -> list[AdWindow]:
    """Windows ready to record (over, past the archive delay), oldest first."""
    now = now or datetime.now(timezone.utc)
    ready_before = now - timedelta(minutes=settings.windows.archive_delay_min)
    with Session() as s:
        q = (select(AdWindow).where(AdWindow.status == "pending", AdWindow.end_at <= ready_before)
             .order_by(AdWindow.start_at))
        if source_id is not None:
            q = q.where(AdWindow.source_id == source_id)
        if kind is not None:
            q = q.where(AdWindow.kind == kind)
        rows = list(s.scalars(q))
        if day is not None:
            lo = settings.local_dt(day, "00:00")
            rows = [w for w in rows if lo <= w.start_at < lo + timedelta(days=1)]
        rows = rows[:limit] if limit else rows
        for r in rows:
            s.expunge(r)
        return rows
