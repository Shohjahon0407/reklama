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
from panel.data.knowledge import load_view
from panel.settings import Settings, resolve_path
from panel.web import evidence_span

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
    filters: dict = field(default_factory=dict)  # view, channel, risk, rule, category, q as applied
    filtered: bool = False  # any filter beyond the view tab (the channel is a scope, like the day)
    channel_rows: list[dict] = field(default_factory=list)  # one row per channel for the day, never scoped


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


SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}
SNIPPET_PAD = 140  # characters of context on each side of a quote


def clock(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _chunks(con: sqlite3.Connection, analysis_id: int) -> list[dict]:
    rows = _rows(con, """SELECT c.source_id, c.kind, c.frame_index, c.text, c.visual_description, c.extraction_id,
                                e.meta FROM chunks c LEFT JOIN extractions e ON e.id = c.extraction_id
                         WHERE c.analysis_id = ? ORDER BY c.ord, c.id""", (analysis_id,))
    for c in rows:
        meta = jload(c.pop("meta"), {}) or {}
        c["time"] = meta.get("time_sec") if isinstance(meta, dict) else None
        c["clock"] = clock(c["time"])
        c["has_image"] = c["kind"] == "video_frame" and bool(isinstance(meta, dict) and meta.get("file"))
    return rows


def _snippet(text: str | None, v: dict) -> dict | None:
    """The quote inside its chunk with some context, or None when the quote is not in the chunk."""
    span = evidence_span(text or "", v.get("match_start"), v.get("match_end"), v.get("matched_text"))
    if span is None and v.get("evidence_quote"):
        pos = (text or "").find(v["evidence_quote"])
        span = (pos, pos + len(v["evidence_quote"])) if pos >= 0 else None
    if span is None:
        return None
    s, e = span
    lo, hi = max(0, s - SNIPPET_PAD), min(len(text), e + SNIPPET_PAD)
    return {"before": ("…" if lo else "") + text[lo:s], "match": text[s:e],
            "after": text[e:hi] + ("…" if hi < len(text) else "")}


def _where(v: dict, by_source: dict[str, dict]) -> dict:
    """Where in the spot the quote was found: a frame (with its time in the clip), the audio, or the metadata."""
    src = v.get("matched_source") or v.get("evidence_source") or ""
    chunk = by_source.get(src)
    kind = src.split(":", 1)[0]
    out = {"source": src, "kind": {"video_frame": "frame", "video_audio": "audio", "post_meta": "meta"}.get(kind, "other"),
           "time": None, "clock": None, "frame": None, "extraction_id": None, "snippet": None}
    if chunk is None:
        return out
    if out["kind"] == "frame":
        out.update(time=chunk["time"], clock=chunk["clock"], frame=chunk["frame_index"],
                   extraction_id=chunk["extraction_id"] if chunk["has_image"] else None)
    target = chunk["visual_description"] if v.get("match_method") == "visual" else chunk["text"]
    out["snippet"] = _snippet(target, v)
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
                   a.summary_uz, a.finished_at, a.media_gaps
            FROM analyses a WHERE a.gate = 'tv' AND a.status = 'done' AND a.item_id IN ({marks})
              AND a."trigger" NOT IN ('eval', 'dry')
            ORDER BY a.id DESC""", tuple(item_ids))
        out: dict[str, dict] = {}
        for r in rows:
            if r["item_id"] in out:
                continue
            r["categories"] = jload(r["categories"], []) or []
            r["media_gaps"] = jload(r["media_gaps"], []) or []
            chunks = _chunks(con, r["id"])
            by_source = {c["source_id"]: c for c in chunks}
            r["transcript"] = next((c["text"] for c in chunks if c["kind"] == "video_audio" and c["text"]), None)
            r["frames"] = [c for c in chunks if c["kind"] == "video_frame"]
            # SELECT *: older core.db files lack some of the newer columns; .get() below covers them.
            violations = _rows(con, "SELECT * FROM violations WHERE analysis_id = ? ORDER BY id", (r["id"],))
            for v in violations:
                v["refs"] = jload(v.get("source_refs"), []) or []
                v["where"] = _where(v, by_source)
            violations.sort(key=lambda v: (SEVERITY_ORDER.get(v.get("severity"), 9), v["id"]))
            r["violations"] = violations
            out[r["item_id"]] = r
        return out
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def frame_file(settings: Settings, extraction_id: int) -> str | None:
    """Path of a stored video frame, relative to core_data/frames/ (the core keeps it there after OCR)."""
    try:
        con = connect(settings.core_db)
    except sqlite3.Error:
        return None
    try:
        row = con.execute("SELECT meta FROM extractions WHERE id = ? AND kind = 'video_frame'",
                          (extraction_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    meta = jload(row[0], {}) if row else {}
    rel = meta.get("file") if isinstance(meta, dict) else None
    return rel.removeprefix("frames/") if isinstance(rel, str) and rel.startswith("frames/") else None


def _knowledge(settings: Settings):
    try:
        return load_view(settings.knowledge_dir)
    except Exception:  # noqa: BLE001 - rule titles are a nicety; the page must render without them
        return None


def _explain(creatives: list[dict], kv) -> None:
    """Rule titles and law references for the violations shown."""
    for c in creatives:
        for v in (c.get("analysis") or {}).get("violations", []):
            v["rule_title"] = kv.rule_title(v["rule_id"]) if kv else None
            refs = [kv.citation(r) for r in v["refs"]] if kv else []
            v["law"] = [{"label": r.label, "url": r.url, "ref": r.ref} for r in refs if r] or \
                [{"label": r, "url": None, "ref": r} for r in v["refs"]]
            fine = kv.ref(v.get("fine_ref")) if kv else None
            v["fine"] = {"label": fine.label, "url": fine.url, "ref": fine.ref} if fine else None


VIEWS = ("all", "confirmed", "risk", "ads", "promo", "pending")
VIEW_KEEP = {"ads": ("risk", "ad"), "promo": ("promo",), "pending": ("pending",)}
RISK_ORDER = {"high": 0, "medium": 1, "low": 2}


def verdict(c: dict) -> str:
    """risk (needs a look) | ad (clean ad) | promo (not an ad) | pending (no analysis yet)."""
    a = c.get("analysis")
    if not a:
        return "pending"
    if a.get("risk_level") in RISK_ORDER:
        return "risk"
    return "ad" if a.get("is_ad") else "promo"


def _confirmed_spot(c: dict) -> bool:
    a = c.get("analysis") or {}
    return a.get("is_ad") != 0 and any(v.get("confirmed") for v in a.get("violations", []))


def _matches(c: dict, f: dict) -> bool:
    a = c.get("analysis") or {}
    if f["view"] == "confirmed" and not c["confirmed"]:
        return False
    if f["view"] == "risk" and not c["review"]:
        return False
    if f["view"] in VIEW_KEEP and c["verdict"] not in VIEW_KEEP[f["view"]]:
        return False
    if f["risk"] and a.get("risk_level") != f["risk"]:
        return False
    if f["rule"] and not any(v["rule_id"] == f["rule"] and (f["view"] != "confirmed" or v.get("confirmed"))
                            for v in a.get("violations", [])):
        return False
    if f["category"] and f["category"] not in a.get("categories", []):
        return False
    q = f["q"].casefold()
    if q:
        if q.startswith("#") and q[1:].isdigit():
            return str(c["id"]) == q[1:]
        hay = " ".join(str(x or "") for x in (
            c["id"], c.get("advertiser"), a.get("summary_uz"), a.get("transcript"), *a.get("categories", []),
            *(v["rule_id"] for v in a.get("violations", [])), *(fr.get("text") for fr in a.get("frames", []))))
        if q not in hay.casefold():
            return False
    return True


def _channel_rows(sources: dict[int, dict], win_rows: list[dict], caps: list[dict], blocks: list[dict],
                  airings: list[dict], by_id: dict[int, dict]) -> list[dict]:
    """What each channel recorded and what was found in it on the day (blocks need their duration set)."""
    out = []
    for sid, src in sources.items():
        cids = {a["creative_id"] for a in airings if a["source_id"] == sid}
        cp = [c for c in caps if c["source_id"] == sid]
        bl = [b for b in blocks if b["source_id"] == sid]
        done = [c["end_at"] for c in cp if c["status"] == "ok" and c["end_at"]]
        verdicts = Counter(by_id[cid]["verdict"] for cid in cids if cid in by_id)
        row = {"id": sid, "slug": src["username"], "title": src["title"] or src["username"],
               "active": bool(src["is_active"]), "windows": sum(r["n"] for r in win_rows if r["source_id"] == sid),
               "recorded": len(done), "processed": sum(1 for c in cp if c["processed_at"]),
               "recording": sum(1 for c in cp if c["status"] == "running"),
               "failed": sum(1 for c in cp if c["status"] == "failed"), "last": max(done, default=None),
               "blocks": len(bl), "ad_seconds": sum(b["duration"] or 0 for b in bl), "spots": len(cids),
               "airings": sum(1 for a in airings if a["source_id"] == sid),
               "confirmed": sum(by_id[cid]["confirmed"] for cid in cids if cid in by_id),
               "review": sum(by_id[cid]["review"] for cid in cids if cid in by_id),
               "pending": verdicts.get("pending", 0)}
        if row["active"] or row["windows"] or row["spots"]:
            out.append(row)
    return out


def overview(settings: Settings, day: date | None = None, view: str = "all", *, channel: str | None = None,
             risk: str | None = None, rule: str | None = None, category: str | None = None, q: str | None = None,
             analyses: bool = True) -> TvOverview:
    """analyses=False skips core.db and the knowledge base (the progress partial polls every few seconds).
    channel: a source username (zortv, sevimli, ...); scopes everything except the per-channel table."""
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
        win_rows = _rows(con, """SELECT source_id, status, COUNT(*) AS n FROM ad_windows
                                 WHERE start_at >= :lo AND start_at < :hi GROUP BY source_id, status""", p)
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

    an = _analyses(settings.core_db, [c["item_id"] for c in creatives if c["item_id"]]) if analyses else {}
    per_block: dict[int, list[int]] = defaultdict(list)
    per_day: dict[int, Counter] = defaultdict(Counter)
    times: dict[int, list[datetime]] = defaultdict(list)
    src_times: dict[int, dict[int, list[datetime]]] = defaultdict(lambda: defaultdict(list))
    for a in airings:
        if a["block_id"] is not None and a["creative_id"] not in per_block[a["block_id"]]:
            per_block[a["block_id"]].append(a["creative_id"])
        per_day[a["creative_id"]][a["source_id"]] += 1
        times[a["creative_id"]].append(a["start_at"])
        src_times[a["creative_id"]][a["source_id"]].append(a["start_at"])
    name = lambda sid: (sources.get(sid) or {}).get("title") or str(sid)  # noqa: E731
    for b in blocks:
        b["channel"] = name(b["source_id"])
        b["duration"] = (b["end_at"] - b["start_at"]).total_seconds() if b["start_at"] and b["end_at"] else None
        b["creatives"] = per_block.get(b["id"], [])
    for c in creatives:
        c["analysis"] = an.get(c["item_id"] or "")
        c["today"] = [{"slug": (sources.get(s) or {}).get("username"), "title": name(s), "n": n,
                       "times": src_times[c["id"]][s]} for s, n in per_day[c["id"]].most_common()]
        c["today_total"] = sum(per_day[c["id"]].values())
        c["times"] = times[c["id"]]
        c["verdict"] = verdict(c)
        c["confirmed"] = _confirmed_spot(c)
        c["review"] = not c["confirmed"] and (c["verdict"] == "risk" or bool((c["analysis"] or {}).get("violations")))
        c["advertiser"] = (c["analysis"] or {}).get("advertiser_guess") or None
    creatives.sort(key=lambda c: (
        not c["confirmed"],
        RISK_ORDER.get((c["analysis"] or {}).get("risk_level"), 3),
        {"risk": 0, "ad": 1, "pending": 2, "promo": 3}[c["verdict"]], -c["today_total"], c["id"]))
    by_id = {c["id"]: c for c in creatives}
    for b in blocks:
        b["spots"] = [{"id": cid, "advertiser": by_id[cid]["advertiser"] if cid in by_id else None,
                       "verdict": by_id[cid]["verdict"] if cid in by_id else "pending",
                       "risk": ((by_id.get(cid) or {}).get("analysis") or {}).get("risk_level")}
                      for cid in b["creatives"]]
    channel_rows = _channel_rows(sources, win_rows, caps, blocks, airings, by_id)
    picked = next((s for s in sources.values() if channel and s["username"] == channel.strip()), None)
    sid = picked["id"] if picked else None
    if sid is not None:
        blocks = [b for b in blocks if b["source_id"] == sid]
        airings = [a for a in airings if a["source_id"] == sid]
        caps = [c for c in caps if c["source_id"] == sid]
        hours = [h for h in hours if h["source_id"] == sid]
        creatives = [c for c in creatives if per_day[c["id"]].get(sid)]
    windows = Counter()
    for r in win_rows:
        if sid is None or r["source_id"] == sid:
            windows[r["status"]] += r["n"]
    running = [r for r in _running(root / "capture") if sid is None or r.name.startswith(f"{picked['username']}/")]
    if analyses:
        _explain(creatives, _knowledge(settings))
    risky = [c for c in creatives if c["verdict"] == "risk"]
    rule_rows = [v for c in creatives if view != "risk" or c["review"]
                 for v in (c["analysis"] or {}).get("violations", []) if view != "confirmed" or v.get("confirmed")]
    rules = Counter(v["rule_id"] for v in rule_rows)
    rule_titles = {v["rule_id"]: v.get("rule_title") for v in rule_rows}
    categories = Counter(cat for c in creatives if c["analysis"] for cat in c["analysis"]["categories"])
    advertisers = Counter()
    for c in creatives:
        if c["verdict"] in ("risk", "ad") and c["advertiser"]:
            advertisers[c["advertiser"]] += per_day[c["id"]][sid] if sid is not None else c["today_total"]
    full_hours = [h for h in hours if (h["covered_seconds"] or 0) >= 3540]
    verdicts = Counter(c["verdict"] for c in creatives)
    summary = {
        "ad_seconds": sum(b.get("duration") or 0 for b in blocks), "blocks": len(blocks),
        "blocks_without_spots": sum(1 for b in blocks if not b["creatives"]),
        "creatives": len(creatives), "airings": len(airings), "verdicts": dict(verdicts),
        "confirmed": sum(c["confirmed"] for c in creatives),
        "review": sum(c["review"] for c in creatives),
        "rules": rules.most_common(), "violations": sum(rules.values()),
        "advertisers": advertisers.most_common(6),
        "rule_titles": rule_titles, "categories": categories.most_common(),
        "max_hour": max(full_hours, key=lambda h: h["pct"] or 0) if full_hours else None,
    }
    view = view if view in VIEWS else "all"
    filters = {"view": view, "channel": picked["username"] if picked else "",
               "risk": risk if risk in RISK_ORDER else "", "rule": (rule or "").strip(),
               "category": (category or "").strip(), "q": (q or "").strip()[:100]}
    creatives = [c for c in creatives if _matches(c, filters)]
    recordings = [dict(c, channel=name(c["source_id"])) for c in caps
                  if c["path"] and not c["raw_deleted_at"] and (root / c["path"]).is_file()]
    for h in hours:
        h["channel"] = name(h["source_id"])
        h["full"] = (h["covered_seconds"] or 0) >= 3540
        h["over"] = h["full"] and (h["pct"] or 0) > 20.0
    return TvOverview(
        True, None, day, days, list(sources.values()), dict(windows), sum(windows.values()),
        dict(Counter(c["status"] for c in caps)), running,
        sum(1 for c in caps if c["processed_at"]), sum(1 for c in caps if c["raw_deleted_at"]),
        sum(1 for c in caps if c["path"] and not c["raw_deleted_at"]),
        {"blocks": len(blocks), "creatives": summary["creatives"], "airings": len(airings), **{f"all_{k}": v for k, v in totals.items()}},
        dict(items), hours, blocks, creatives, recordings, risky, summary, view,
        _log_tail(root / "logs" / "tv.log"), timefmt.utcnow(), filters,
        any(filters[k] for k in ("risk", "rule", "category", "q")), channel_rows)
