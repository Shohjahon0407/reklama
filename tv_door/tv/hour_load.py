"""Ad seconds per clock hour, from ad blocks, for hours that were recorded in full (full_hour windows).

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


def _local_hours(settings: Settings, a: datetime, b: datetime) -> list[datetime]:
    """UTC starts of the local clock hours that lie completely inside [a, b)."""
    tz = settings.tz
    la = a.astimezone(tz)
    first = la.replace(minute=0, second=0, microsecond=0)
    if first < la:
        first += timedelta(hours=1)
    out = []
    h = first
    while h + timedelta(hours=1) <= b.astimezone(tz):
        out.append(h.astimezone(timezone.utc))
        h += timedelta(hours=1)
    return out


def compute(Session: sessionmaker, settings: Settings) -> list[HourLoad]:
    """Recomputes hour_load for every full hour covered by a processed full_hour recording."""
    rows: list[HourLoad] = []
    with Session.begin() as s:
        caps = s.execute(select(Capture, AdWindow).join(AdWindow, Capture.window_id == AdWindow.id).where(
            AdWindow.kind == "full_hour", Capture.status == "ok", Capture.processed_at.is_not(None))).all()
        for cap, _w in caps:
            for h0 in _local_hours(settings, cap.start_at, cap.end_at):
                h1 = h0 + timedelta(hours=1)
                blocks = list(s.scalars(select(Block).where(Block.source_id == cap.source_id, Block.start_at < h1,
                                                            Block.end_at > h0)))
                spans = sorted((max(b.start_at, h0), min(b.end_at, h1)) for b in blocks)
                ad = 0.0
                cur_a = cur_b = None
                for a, b in spans:  # union, blocks of two recordings may overlap
                    if cur_b is None or a > cur_b:
                        if cur_b is not None:
                            ad += (cur_b - cur_a).total_seconds()
                        cur_a, cur_b = a, b
                    else:
                        cur_b = max(cur_b, b)
                if cur_b is not None:
                    ad += (cur_b - cur_a).total_seconds()
                covered = _overlap(cap.start_at, cap.end_at, h0, h1)
                row = s.scalars(select(HourLoad).where(HourLoad.source_id == cap.source_id, HourLoad.hour_start == h0,
                                                       HourLoad.method == "blocks")).first()
                if row is None:
                    row = HourLoad(source_id=cap.source_id, hour_start=h0, method="blocks", ad_seconds=0,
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
