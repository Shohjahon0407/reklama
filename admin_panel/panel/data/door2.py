"""Door 2 (TV, itv.uz): door2.db and the core's analyses of TV spots, read-only.

door2.db sits next to door1_data (main_yadro/door2_data/, or DATA_ROOT/door2_data/); PANEL_DOOR2_DATA_DIR
overrides it. Every connection is mode=ro, like the other readers. Times in door2.db are naive UTC.
"""

from __future__ import annotations

import os
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from panel import timefmt
from panel.data.db import connect, jload
from panel.settings import Settings, resolve_path

LOG_TAIL_LINES = 30
LOG_TAIL_BYTES = 64 * 1024
BYTES_PER_SEC_ESTIMATE = 2_020_000 / 8  # lowest iTV rendition, for the progress of a running recording


def data_dir(settings: Settings) -> Path:
    env = os.environ.get("PANEL_DOOR2_DATA_DIR")
    if env and settings.data_root is None:
        return resolve_path(env)
    if settings.data_root is not None:
        return settings.data_root / "door2_data"
    return settings.door1_data_dir.parent / "door2_data"


def db_path(settings: Settings) -> Path:
    return data_dir(settings) / "door2.db"


@dataclass
class Running:
    name: str
    size: int
    seconds_est: float
    modified: datetime


@dataclass
class TvOverview:
    available: bool
    message: str | None = None
    day: date | None = None
    days: list[date] = field(default_factory=list)
    channels: list[dict] = field(default_factory=list)
    windows: dict = field(default_factory=dict)  # status -> count, for `day`
    windows_total: int = 0
    captures: dict = field(default_factory=dict)  # status -> count
    running: list[Running] = field(default_factory=list)
    processed: int = 0
    raw_deleted: int = 0
    raw_kept: int = 0
    counts: dict = field(default_factory=dict)
    items: dict = field(default_factory=dict)  # analysis_status -> count
    hours: list[dict] = field(default_factory=list)
    blocks: list[dict] = field(default_factory=list)
    creatives: list[dict] = field(default_factory=list)
    recordings: list[dict] = field(default_factory=list)  # finished raw captures still on disk
    risky: list[dict] = field(default_factory=list)  # creatives of the day whose analysis needs a look
    summary: dict = field(default_factory=dict)
    view: str = "all"
    log: list[str] = field(default_factory=list)
    updated_at: datetime | None = None


def _rows(con: sqlite3.Connection, sql: str, params: dict | tuple = ()) -> list[dict]:
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute(sql, params).fetchall()]


def _bounds(day: date) -> tuple[str, str]:
    start = datetime(day.year, day.month, day.day, tzinfo=timefmt.TASHKENT)
    return timefmt.db_time(start), timefmt.db_time(start + timedelta(days=1))


def _times(rows: list[dict], *keys: str) -> list[dict]:
    for r in rows:
        for k in keys:
            r[k] = timefmt.parse_db_time(r.get(k))
    return rows


def _log_tail(path: Path) -> list[str]:
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - LOG_TAIL_BYTES))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-LOG_TAIL_LINES:]


def _running(capture_dir: Path) -> list[Running]:
    out = []
    try:
        # <name>.mp4.ts while segments arrive, <name>.mp4.part while ffmpeg remuxes
        parts = sorted([*capture_dir.glob("*/*/*.mp4.ts"), *capture_dir.glob("*/*/*.part")])
    except OSError:
        return out
    for p in parts:
        try:
            st = p.stat()
        except OSError:
            continue
        out.append(Running(f"{p.parent.parent.name}/{p.parent.name}/{p.name}", st.st_size,
                           st.st_size / BYTES_PER_SEC_ESTIMATE,
                           datetime.fromtimestamp(st.st_mtime, timezone.utc)))
    return out


def _analyses(core_db: Path, item_ids: list[str]) -> dict[str, dict]:
    if not item_ids or not core_db.exists():
        return {}
    marks = ",".join("?" * len(item_ids))
    try:
        con = connect(core_db)
    except sqlite3.Error:
        return {}
    try:
        rows = _rows(con, f"""
            SELECT a.id, a.item_id, a.is_ad, a.ad_confidence, a.advertiser_guess, a.categories, a.risk_level,
                   a.summary_uz, a.finished_at
            FROM analyses a WHERE a.gate = 'tv' AND a.status = 'done' AND a.item_id IN ({marks})
            ORDER BY a.finished_at DESC, a.id DESC""", tuple(item_ids))
        out: dict[str, dict] = {}
        for r in rows:
            if r["item_id"] in out:
                continue
            r["categories"] = jload(r["categories"], []) or []
            r["violations"] = _rows(con, "SELECT rule_id, severity, verified_evidence, evidence_quote "
                                         "FROM violations WHERE analysis_id = ?", (r["id"],))
            out[r["item_id"]] = r
        return out
    except sqlite3.Error:
        return {}
    finally:
        con.close()


VIEWS = ("all", "risk", "ads", "promo")
RISK_ORDER = {"high": 0, "medium": 1, "low": 2}


def verdict(c: dict) -> str:
    """risk (needs a look) | ad (clean ad) | promo (not an ad) | pending (no analysis yet)."""
    a = c.get("analysis")
    if not a:
        return "pending"
    if a.get("risk_level") in RISK_ORDER:
        return "risk"
    return "ad" if a.get("is_ad") else "promo"


def overview(settings: Settings, day: date | None = None, view: str = "all") -> TvOverview:
    root = data_dir(settings)
    path = root / "door2.db"
    if not path.exists():
        return TvOverview(False, f"TV ma'lumotlari hali yo'q: {path} topilmadi (`python -m tv run`).")
    con = connect(path, immutable=settings.read_only)
    try:
        days = sorted({timefmt.local(timefmt.parse_db_time(r["s"])).date()
                       for r in _rows(con, "SELECT DISTINCT substr(start_at, 1, 13) || ':00:00' AS s FROM ad_windows "
                                           "WHERE status != 'pending' OR kind != 'epg'")}, reverse=True)
        if day is None:
            day = days[0] if days else timefmt.local(timefmt.utcnow()).date()
        lo, hi = _bounds(day)
        p = {"lo": lo, "hi": hi}
        sources = {r["id"]: r for r in _rows(con, "SELECT id, username, title, external_id, is_active, stage "
                                                  "FROM sources ORDER BY stage, id")}
        windows = Counter({r["status"]: r["n"] for r in _rows(con, """
            SELECT status, COUNT(*) AS n FROM ad_windows WHERE start_at >= :lo AND start_at < :hi
            GROUP BY status""", p)})
        caps = _times(_rows(con, """SELECT id, source_id, start_at, end_at, mode, status, path, duration_sec,
                                           raw_deleted_at, processed_at FROM captures
                                    WHERE start_at >= :lo AND start_at < :hi ORDER BY start_at""", p),
                      "start_at", "end_at", "raw_deleted_at", "processed_at")
        blocks = _times(_rows(con, """
            SELECT b.id, b.source_id, b.start_at, b.end_at, b.pieces, b.repeated_pieces, b.method, b.clip_path,
                   (SELECT title FROM programmes pr WHERE pr.source_id = b.source_id AND pr.start_at <= b.start_at
                      AND pr.end_at > b.start_at ORDER BY pr.start_at DESC LIMIT 1) AS programme
            FROM blocks b WHERE b.start_at >= :lo AND b.start_at < :hi ORDER BY b.start_at""", p),
            "start_at", "end_at")
        airings = _times(_rows(con, """SELECT creative_id, source_id, block_id, start_at FROM airings
                                       WHERE start_at >= :lo AND start_at < :hi ORDER BY start_at""", p), "start_at")
        ids = sorted({a["creative_id"] for a in airings})
        creatives = []
        if ids:
            marks = ",".join("?" * len(ids))
            creatives = _times(_rows(con, f"""
                SELECT c.id, c.duration_sec, c.airings_count, c.channels_count, c.seen_once, c.clip_path,
                       c.thumb_path, c.first_aired_at, c.last_aired_at, c.item_id, i.analysis_status
                FROM creatives c LEFT JOIN items i ON i.id = c.item_id WHERE c.id IN ({marks})""", tuple(ids)),
                "first_aired_at", "last_aired_at")
        hours = _times(_rows(con, """SELECT source_id, hour_start, ad_seconds, covered_seconds, pct, blocks
                                     FROM hour_load WHERE hour_start >= :lo AND hour_start < :hi
                                     ORDER BY source_id, hour_start""", p), "hour_start")
        items = Counter({r["analysis_status"]: r["n"] for r in _rows(
            con, "SELECT analysis_status, COUNT(*) AS n FROM items GROUP BY analysis_status")})
        totals = _rows(con, """SELECT (SELECT COUNT(*) FROM blocks) AS blocks, (SELECT COUNT(*) FROM creatives) AS
                               creatives, (SELECT COUNT(*) FROM airings) AS airings,
                               (SELECT COUNT(*) FROM programmes) AS programmes""")[0]
    finally:
        con.close()

    an = _analyses(settings.core_db, [c["item_id"] for c in creatives if c["item_id"]])
    per_block: dict[int, list[int]] = defaultdict(list)
    per_day: dict[int, Counter] = defaultdict(Counter)
    for a in airings:
        if a["block_id"] is not None and a["creative_id"] not in per_block[a["block_id"]]:
            per_block[a["block_id"]].append(a["creative_id"])
        per_day[a["creative_id"]][a["source_id"]] += 1
    name = lambda sid: (sources.get(sid) or {}).get("title") or str(sid)  # noqa: E731
    for b in blocks:
        b["channel"] = name(b["source_id"])
        b["duration"] = (b["end_at"] - b["start_at"]).total_seconds() if b["start_at"] and b["end_at"] else None
        b["creatives"] = per_block.get(b["id"], [])
    for c in creatives:
        c["analysis"] = an.get(c["item_id"] or "")
        c["today"] = [(name(s), n) for s, n in per_day[c["id"]].most_common()]
        c["today_total"] = sum(per_day[c["id"]].values())
        c["verdict"] = verdict(c)
        c["advertiser"] = (c["analysis"] or {}).get("advertiser_guess") or None
    creatives.sort(key=lambda c: (
        RISK_ORDER.get((c["analysis"] or {}).get("risk_level"), 3),
        {"risk": 0, "ad": 1, "pending": 2, "promo": 3}[c["verdict"]], -c["today_total"], c["id"]))
    by_id = {c["id"]: c for c in creatives}
    for b in blocks:
        b["spots"] = [{"id": cid, "advertiser": by_id[cid]["advertiser"] if cid in by_id else None,
                       "verdict": by_id[cid]["verdict"] if cid in by_id else "pending",
                       "risk": ((by_id.get(cid) or {}).get("analysis") or {}).get("risk_level")}
                      for cid in b["creatives"]]
    risky = [c for c in creatives if c["verdict"] == "risk"]
    rules = Counter(v["rule_id"] for c in risky for v in c["analysis"]["violations"])
    advertisers = Counter()
    for c in creatives:
        if c["verdict"] in ("risk", "ad") and c["advertiser"]:
            advertisers[c["advertiser"]] += c["today_total"]
    full_hours = [h for h in hours if (h["covered_seconds"] or 0) >= 3540]
    verdicts = Counter(c["verdict"] for c in creatives)
    summary = {
        "ad_seconds": sum(b.get("duration") or 0 for b in blocks), "blocks": len(blocks),
        "blocks_without_spots": sum(1 for b in blocks if not b["creatives"]),
        "creatives": len(creatives), "airings": len(airings), "verdicts": dict(verdicts),
        "rules": rules.most_common(), "violations": sum(rules.values()),
        "advertisers": advertisers.most_common(6),
        "max_hour": max(full_hours, key=lambda h: h["pct"] or 0) if full_hours else None,
    }
    view = view if view in VIEWS else "all"
    if view != "all":
        keep = {"risk": ("risk",), "ads": ("risk", "ad"), "promo": ("promo",)}[view]
        creatives = [c for c in creatives if c["verdict"] in keep]
    recordings = [dict(c, channel=name(c["source_id"])) for c in caps
                  if c["path"] and not c["raw_deleted_at"] and (root / c["path"]).is_file()]
    for h in hours:
        h["channel"] = name(h["source_id"])
        h["full"] = (h["covered_seconds"] or 0) >= 3540
        h["over"] = h["full"] and (h["pct"] or 0) > 20.0
    return TvOverview(
        True, None, day, days, list(sources.values()), dict(windows), sum(windows.values()),
        dict(Counter(c["status"] for c in caps)), _running(root / "capture"),
        sum(1 for c in caps if c["processed_at"]), sum(1 for c in caps if c["raw_deleted_at"]),
        sum(1 for c in caps if c["path"] and not c["raw_deleted_at"]),
        {"blocks": len(blocks), "creatives": summary["creatives"], "airings": len(airings), **{f"all_{k}": v for k, v in totals.items()}},
        dict(items), hours, blocks, creatives, recordings, risky, summary, view,
        _log_tail(root / "logs" / "tv.log"), timefmt.utcnow())
