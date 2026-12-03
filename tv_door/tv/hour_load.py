"""Ad seconds per clock hour, from ad blocks, for hours recorded end to end (full_hour or live windows).

A measurement only. Whether a share breaks the law is for the core to say, from the law text it fetched
itself; nothing here knows a limit.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tv.settings import Settings
from tvdb.models import AdWindow, Block, Capture, HourLoad

FULL_HOUR_SEC = 3600


def _overlap(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> float:
    return max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds())


MEASURED_KINDS = ("full_hour", "live")  # windows recorded end to end (EPG windows only cover boundaries)
MIN_COVERED_SEC = 300  # hours recorded for less than this get no row (the pad of a neighbouring window)


def _union(spans: list[tuple[datetime, datetime]]) -> float:
    total, cur_a, cur_b = 0.0, None, None
    for a, b in sorted(spans):
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                total += (cur_b - cur_a).total_seconds()
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        total += (cur_b - cur_a).total_seconds()
    return total


def _touched_hours(settings: Settings, a: datetime, b: datetime) -> list[datetime]:
    """UTC starts of the local clock hours that [a, b) overlaps."""
    h = a.astimezone(settings.tz).replace(minute=0, second=0, microsecond=0)
    out = []
    while h < b.astimezone(settings.tz):
        out.append(h.astimezone(timezone.utc))
        h += timedelta(hours=1)
    return out


def compute(Session: sessionmaker, settings: Settings) -> list[HourLoad]:
    """Recomputes hour_load for every clock hour touched by a processed end-to-end recording (full_hour or
    live windows). covered_seconds is the union of all such recordings in the hour, so contiguous live
    chunks add up to a full hour; ad_seconds is the union of the ad blocks in it."""
    rows: list[HourLoad] = []
    with Session.begin() as s:
        caps = s.scalars(select(Capture).join(AdWindow, Capture.window_id == AdWindow.id).where(
            AdWindow.kind.in_(MEASURED_KINDS), Capture.status == "ok", Capture.processed_at.is_not(None))).all()
        hours: dict[tuple[int, datetime], list[tuple[datetime, datetime]]] = {}
        for cap in caps:
            for h0 in _touched_hours(settings, cap.start_at, cap.end_at):
                h1 = h0 + timedelta(hours=1)
                if _overlap(cap.start_at, cap.end_at, h0, h1) > 0:
                    hours.setdefault((cap.source_id, h0), []).append((max(cap.start_at, h0), min(cap.end_at, h1)))
        for (source_id, h0), spans in sorted(hours.items(), key=lambda kv: (kv[0][0], kv[0][1])):
            covered = min(_union(spans), float(FULL_HOUR_SEC))
            if covered < MIN_COVERED_SEC:
                continue
            h1 = h0 + timedelta(hours=1)
            blocks = list(s.scalars(select(Block).where(Block.source_id == source_id, Block.start_at < h1,
                                                        Block.end_at > h0)))
            ad = _union([(max(b.start_at, h0), min(b.end_at, h1)) for b in blocks])  # recordings may overlap
            row = s.scalars(select(HourLoad).where(HourLoad.source_id == source_id, HourLoad.hour_start == h0,
                                                   HourLoad.method == "blocks")).first()
            if row is None:
                row = HourLoad(source_id=source_id, hour_start=h0, method="blocks", ad_seconds=0,
                               covered_seconds=0, pct=0)
                s.add(row)
            row.ad_seconds = round(ad, 1)
            row.covered_seconds = round(covered, 1)
            row.pct = round(100.0 * ad / FULL_HOUR_SEC, 2)
            row.blocks = len(blocks)
            row.computed_at = datetime.now(timezone.utc)
            rows.append(row)
        s.flush()
        for r in rows:
            s.expunge(r)
    return rows
