"""door1.db (Telegram door): channels, posts, media, evidence, fetch runs, video queue.

Every SQL statement the panel runs against door1.db lives here; core data that belongs next to a post
(its current analysis) is joined through the attached "core" schema when it is available.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta

from panel import timefmt
from panel.data.db import CURRENT_ANALYSES_CTE, CoreState, Reader, current_analysis_id_sql, in_clause, jload
from panel.schemas import (
    AnalysisBrief,
    ChannelErrorOut,
    ChannelRow,
    CycleInfo,
    EntityOut,
    FeedMessage,
    FetchRunOut,
    ItemDetail,
    ItemFilters,
    ItemPage,
    ItemRow,
    MediaOut,
    SnapshotOut,
    VideoOut,
)
from panel.textdiff import word_diff

GATE = "telegram"
PREVIEW_CHARS = 200
VIDEO_QUEUE_STATUSES = ("queued", "deferred", "failed")


def media_url(local_path: str | None) -> str | None:
    """door1_data-relative 'media/ab/abcd.jpg' -> the panel URL '/media/ab/abcd.jpg'."""
    if not local_path:
        return None
    p = local_path.replace("\\", "/")
    return "/media/" + p[len("media/"):] if p.startswith("media/") else None


def _media(row) -> MediaOut:
    meta = jload(row["meta"], {}) or {}
    stored = row["status"] == "stored" and bool(row["local_path"])
    attempts = meta.get("attempts")
    return MediaOut(
        id=row["id"], type=row["type"], kind=meta.get("kind"), status=row["status"], position=row["position"],
        url=media_url(row["local_path"]) if stored else None, original_url=row["original_url"],
        page_url=meta.get("page_url"), mime=row["mime"], size_bytes=row["size_bytes"], width=row["width"],
        height=row["height"], duration_sec=row["duration_sec"], sha256=row["sha256"], reason=meta.get("reason"),
        downloadable=meta.get("downloadable"), attempts=int(attempts) if isinstance(attempts, (int, float)) else None,
        thumb_of_position=meta.get("thumb_of_position"),
    )


_MEDIA_COLS = ("id, item_id, type, original_url, local_path, sha256, mime, size_bytes, width, height, "
               "duration_sec, position, status, meta")


def _media_for(r: Reader, item_ids: list[str]) -> dict[str, list[MediaOut]]:
    if not item_ids:
        return {}
    clause, params = in_clause(item_ids)
    out: dict[str, list[MediaOut]] = {}
    for row in r.rows(f"SELECT {_MEDIA_COLS} FROM media WHERE item_id IN ({clause}) ORDER BY item_id, position, id",
                      params):
        out.setdefault(row["item_id"], []).append(_media(row))
    if r.immutable:  # a demo snapshot copies only the selected posts' files
        media_dir = r.door1_db.parent / "media"
        for m in (m for ms in out.values() for m in ms if m.url):
            if not (media_dir / m.url[len("/media/"):]).is_file():
                m.url, m.missing = None, True
    return out


def media_by_sha(r: Reader, item_id: str) -> dict[str, str]:
    """sha256 -> panel URL of the item's stored files (to show the image an OCR chunk came from)."""
    return {row["sha256"]: media_url(row["local_path"]) for row in r.rows(
        "SELECT sha256, local_path FROM media WHERE item_id = ? AND status = 'stored' AND sha256 IS NOT NULL",
        (item_id,)) if media_url(row["local_path"])}


def preview(text: str | None, limit: int = PREVIEW_CHARS) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    return t if len(t) <= limit else t[:limit].rstrip() + "…"


# --- channels -------------------------------------------------------------------------------


def channels(r: Reader, now: datetime | None = None) -> list[ChannelRow]:
    now = now or timefmt.utcnow()
    tier = "s.tier" if r.door_has("sources", "tier") else "NULL AS tier"
    avatar = "s.avatar_path" if r.door_has("sources", "avatar_path") else "NULL AS avatar_path"
    rows = r.rows(f"""
        SELECT s.id, s.username, s.title, s.subscribers, s.category, s.status, s.last_error, s.is_active, {tier},
               s.last_fetched_at, s.last_post_id, s.added_by, s.added_at, {avatar},
               COUNT(i.id) AS total_posts,
               COALESCE(SUM(CASE WHEN COALESCE(i.posted_at, i.fetched_at) >= :since THEN 1 ELSE 0 END), 0)
                   AS posts_24h,
               MAX(i.posted_at) AS last_posted_at
        FROM sources s LEFT JOIN items i ON i.source_id = s.id
        GROUP BY s.id ORDER BY s.id
    """, {"since": timefmt.db_time(now - timedelta(hours=24))})
    stats: dict[int, tuple[int, int, int]] = {}
    if r.core.available:
        for x in r.rows(f"""
            WITH {CURRENT_ANALYSES_CTE},
            vc AS (SELECT v.analysis_id, COUNT(*) AS n FROM core.violations v
                   JOIN cur ON cur.id = v.analysis_id GROUP BY v.analysis_id)
            SELECT i.source_id, COUNT(*) AS analysed,
                   COALESCE(SUM(CASE WHEN a.is_ad = 1 THEN 1 ELSE 0 END), 0) AS ads,
                   COALESCE(SUM(vc.n), 0) AS signals
            FROM cur JOIN core.analyses a ON a.id = cur.id
            JOIN items i ON i.id = a.item_id AND i.gate = a.gate
            LEFT JOIN vc ON vc.analysis_id = a.id
            WHERE {r.core.scope_filter("a")}
            GROUP BY i.source_id
        """):
            stats[x["source_id"]] = (x["analysed"], x["ads"], x["signals"])
    out = []
    for row in rows:
        analysed, ads, signals = stats.get(row["id"], (0, 0, 0)) if r.core.available else (None, None, None)
        out.append(ChannelRow(
            id=row["id"], username=row["username"], title=row["title"], subscribers=row["subscribers"],
            category=row["category"], status=row["status"], last_error=row["last_error"],
            is_active=bool(row["is_active"]),
            tier=(row["tier"] or "off") if r.door_has("sources", "tier") else None, last_fetched_at=timefmt.parse_db_time(row["last_fetched_at"]),
            last_post_id=row["last_post_id"], added_by=row["added_by"],
            added_at=timefmt.parse_db_time(row["added_at"]), total_posts=row["total_posts"],
            posts_24h=row["posts_24h"], last_posted_at=timefmt.parse_db_time(row["last_posted_at"]),
            analysed=analysed, ads=ads, ad_share=(ads / analysed) if analysed else None,
            violation_signals=signals, avatar_url=avatar_url(r, row["avatar_path"]),
        ))
    return out


def avatar_url(r: Reader, path: str | None) -> str | None:
    url = media_url(path)
    if not url or not (r.door1_db.parent / path).is_file():
        return None
    return url


def deleted_count(r: Reader) -> int | None:
    if not r.door_has("items", "deleted_at"):
        return None
    return r.value("SELECT COUNT(*) FROM items WHERE deleted_at IS NOT NULL", (), 0)


def channel_categories(r: Reader) -> list[str]:
    return [row[0] for row in r.rows(
        "SELECT DISTINCT category FROM sources WHERE category IS NOT NULL AND category != '' ORDER BY 1")]


def channel_usernames(r: Reader) -> list[str]:
    return [row[0] for row in r.rows("SELECT username FROM sources ORDER BY username")]


FIRST_CAPTURE = """CASE WHEN i.is_edited = 1 THEN
    (SELECT s.captured_at FROM snapshots s WHERE s.item_id = i.id AND s.version = 1)
    ELSE i.fetched_at END"""


def first_captured_count(r: Reader, start: datetime, end: datetime) -> int:
    return r.value(f"SELECT COUNT(*) FROM items i WHERE {FIRST_CAPTURE} >= ? AND {FIRST_CAPTURE} < ?",
                   (timefmt.db_time(start).removesuffix(".000000"), timefmt.db_time(end).removesuffix(".000000")), 0)


# --- posts ----------------------------------------------------------------------------------


def _where(f: ItemFilters, core: CoreState, door_deleted: bool = False) -> tuple[list[str], dict, list[str]]:
    where: list[str] = []
    params: dict = {}
    ignored: list[str] = []
    if f.completed:
        where.append("a.id IS NOT NULL" if core.available else "0 = 1")
    if f.analysis_since and core.available:
        where.append("a.finished_at >= :analysis_since")
        params["analysis_since"] = timefmt.db_time(f.analysis_since).removesuffix(".000000")
    if f.analysis_before and core.available:
        where.append("a.finished_at < :analysis_before")
        params["analysis_before"] = timefmt.db_time(f.analysis_before).removesuffix(".000000")
    if f.capture_day:
        where.append(f"{FIRST_CAPTURE} >= :capture_start AND {FIRST_CAPTURE} < :capture_end")
        params["capture_start"] = timefmt.db_time(timefmt.day_start_utc(f.capture_day)).removesuffix(".000000")
        params["capture_end"] = timefmt.db_time(timefmt.day_start_utc(f.capture_day + timedelta(days=1))).removesuffix(".000000")
    if f.channel:
        where.append("s.username = :channel")
        params["channel"] = f.channel.strip().lstrip("@").lower()
    if f.date_from:
        where.append("COALESCE(i.posted_at, i.fetched_at) >= :dfrom")
        params["dfrom"] = timefmt.db_time(timefmt.day_start_utc(f.date_from))
    if f.date_to:
        where.append("COALESCE(i.posted_at, i.fetched_at) < :dto")
        params["dto"] = timefmt.db_time(timefmt.day_start_utc(f.date_to + timedelta(days=1)))
    if f.status:
        where.append("i.analysis_status = :status")
        params["status"] = f.status
    if f.only_edited:
        where.append("i.is_edited = 1")
    if f.only_deleted:
        if door_deleted:
            where.append("i.deleted_at IS NOT NULL")
        else:
            ignored.append("only_deleted")
    if f.q and f.q.strip():
        where.append("instr(pfold(i.text), :q) > 0")
        params["q"] = f.q.strip().casefold()
    core_filters = {"risk": f.risk, "category": f.category, "only_ads": f.only_ads,
                    "only_violations": f.only_violations, "needs_review": f.needs_review}
    if not core.available:
        ignored += [k for k, v in core_filters.items() if v]
        return where, params, ignored
    if f.needs_core:
        # Like every report, analysis filters skip what the core marked out_of_scope unless asked.
        where.append(core.scope_filter("a", f.all_scopes))
    if f.risk:
        where.append("a.risk_level = :risk")
        params["risk"] = f.risk
    if f.category:
        where.append("EXISTS (SELECT 1 FROM json_each(a.categories) je WHERE je.value = :category)")
        params["category"] = f.category
    if f.only_ads:
        where.append("a.is_ad = 1")
    if f.only_violations:
        where.append("EXISTS (SELECT 1 FROM core.violations v WHERE v.analysis_id = a.id)")
    if f.needs_review:
        if core.has_column("analyses", "needs_review"):
            where.append("a.needs_review = 1")
        else:
            ignored.append("needs_review")
    return where, params, ignored


def _from(f: ItemFilters, core: CoreState) -> str:
    sql = "FROM items i LEFT JOIN sources s ON s.id = i.source_id"
    if core.available and f.needs_core:
        sql += f" LEFT JOIN core.analyses a ON a.id = {current_analysis_id_sql('i')}"
    return sql


_ORDER = {
    "fetched": "i.fetched_at DESC, i.id DESC",
    "posted": "COALESCE(i.posted_at, i.fetched_at) DESC, i.id DESC",
}

_ROW_COLS = ("i.id, i.gate, i.external_ref, i.url, i.posted_at, i.fetched_at, CAST(i.fetched_at AS TEXT) AS "
             "fetched_raw, substr(i.text, 1, 600) AS text_head, i.is_edited, i.analysis_status, i.views, "
             "s.username, s.title AS channel_title")


def _row_cols(r: Reader, with_message: bool) -> str:
    deleted = ", i.deleted_at" if r.door_has("items", "deleted_at") else ", NULL AS deleted_at"
    message = ", i.text, i.text_html, i.raw_meta, i.forwarded_from, i.author_signature" if with_message else ""
    return _ROW_COLS + deleted + message


def items_page(r: Reader, f: ItemFilters, page: int = 1, per_page: int = 50, *, with_message: bool = False) -> ItemPage:
    core = r.core
    where, params, ignored = _where(f, core, r.door_has("items", "deleted_at"))
    sql_from = _from(f, core)
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    total = r.value(f"SELECT COUNT(*) {sql_from} {sql_where}", params, 0)
    pages = max(1, math.ceil(total / per_page))
    page = min(max(1, page), pages)
    rows = r.rows(f"SELECT {_row_cols(r, with_message)} {sql_from} {sql_where} ORDER BY {_ORDER[f.sort]} "
                  f"LIMIT :limit OFFSET :offset", {**params, "limit": per_page, "offset": (page - 1) * per_page})
    items = _item_rows(r, rows, with_message=with_message)
    cursor = None
    if f.sort == "fetched":
        top = r.row(f"SELECT CAST(i.fetched_at AS TEXT) AS fr, i.id {sql_from} {sql_where} "
                    f"ORDER BY i.fetched_at DESC, i.id DESC LIMIT 1", params)
        cursor = f"{top['fr']}|{top['id']}" if top else ""
    return ItemPage(core=r.core.info(), filters=f, items=items, total=total, page=page, per_page=per_page,
                    pages=pages, cursor=cursor, ignored_filters=ignored)


def items_after(r: Reader, f: ItemFilters, cursor: str, limit: int = 50, *,
                with_message: bool = False) -> tuple[list[ItemRow], str]:
    """Rows that arrived (or were edited) after `cursor`, newest first, and the new cursor."""
    after_ts, _, after_id = (cursor or "").partition("|")
    core = r.core
    where, params, _ = _where(f, core, r.door_has("items", "deleted_at"))
    if after_ts:
        where.append("(i.fetched_at > :af OR (i.fetched_at = :af AND i.id > :aid))")
        params.update(af=after_ts, aid=after_id)
    sql_from = _from(f, core)
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    rows = r.rows(f"SELECT {_row_cols(r, with_message)} {sql_from} {sql_where} "
                  "ORDER BY i.fetched_at DESC, i.id DESC LIMIT :limit", {**params, "limit": limit})
    new_cursor = f"{rows[0]['fetched_raw']}|{rows[0]['id']}" if rows else cursor
    return _item_rows(r, rows, with_message=with_message), new_cursor


def _item_rows(r: Reader, rows, *, with_message: bool) -> list[ItemRow]:
    ids = [row["id"] for row in rows]
    media = _media_for(r, ids)
    briefs = analysis_briefs(r, ids) if r.core.available else {}
    return [ItemRow(
        id=row["id"], external_ref=row["external_ref"], url=row["url"], channel=row["username"],
        channel_title=row["channel_title"], posted_at=timefmt.parse_db_time(row["posted_at"]),
        fetched_at=timefmt.parse_db_time(row["fetched_at"]), text_preview=preview(row["text_head"]),
        is_edited=bool(row["is_edited"]), analysis_status=row["analysis_status"], views=row["views"],
        media=media.get(row["id"], []), analysis=briefs.get(row["id"]),
        deleted_at=timefmt.parse_db_time(row["deleted_at"]),
        message=FeedMessage(
            text=row["text"] or "", text_html=row["text_html"], raw_meta=jload(row["raw_meta"], {}) or {},
            forwarded_from=row["forwarded_from"], author_signature=row["author_signature"],
        ) if with_message else None,
    ) for row in rows]


def item_cards(r: Reader, item_ids: list[str]) -> list[ItemRow]:
    if not item_ids:
        return []
    clause, params = in_clause(item_ids)
    rows = r.rows(f"SELECT {_row_cols(r, True)} FROM items i LEFT JOIN sources s ON s.id = i.source_id "
                  f"WHERE i.id IN ({clause})", params)
    by_id = {row.id: row for row in _item_rows(r, rows, with_message=True)}
    return [by_id[item_id] for item_id in item_ids if item_id in by_id]


def analysis_briefs(r: Reader, item_ids: list[str]) -> dict[str, AnalysisBrief]:
    """Current analysis of each item (core attached), with violation counts and staleness."""
    if not item_ids or not r.core.available:
        return {}
    clause, params = in_clause(item_ids)
    optional = ", ".join(f"a.{c}" if r.core.has_column("analyses", c) else f"NULL AS {c}"
                         for c in ("scope", "triage_tier", "precedent_hits", "needs_review", "review_reasons"))
    rows = r.rows(f"""
        SELECT a.id, a.item_id, a.is_ad, a.ad_confidence, a.risk_level, a.categories, a.finished_at, a.summary_uz,
               a.evidence_snapshot_id, {optional},
               (SELECT COUNT(*) FROM core.violations v WHERE v.analysis_id = a.id) AS nv,
               (SELECT COUNT(*) FROM core.violations v WHERE v.analysis_id = a.id AND v.verified_evidence = 1) AS nvv,
               (SELECT MAX(sn.id) FROM snapshots sn WHERE sn.item_id = a.item_id) AS latest_snapshot
        FROM core.analyses a
        WHERE a.id IN (SELECT MAX(id) FROM core.analyses
                       WHERE gate = :gate AND item_id IN ({clause}) AND status = 'done'
                             AND "trigger" NOT IN ('eval', 'dry')
                       GROUP BY gate, item_id)
    """, {**params, "gate": GATE})
    return {row["item_id"]: AnalysisBrief(
        id=row["id"], is_ad=None if row["is_ad"] is None else bool(row["is_ad"]),
        ad_confidence=row["ad_confidence"], risk_level=row["risk_level"],
        categories=jload(row["categories"], []) or [], violations=row["nv"], verified_violations=row["nvv"],
        finished_at=timefmt.parse_db_time(row["finished_at"]), snapshot_id=row["evidence_snapshot_id"],
        stale=_stale(row["evidence_snapshot_id"], row["latest_snapshot"]), scope=row["scope"],
        triage_tier=row["triage_tier"], precedents=len(jload(row["precedent_hits"], []) or []),
        needs_review=None if row["needs_review"] is None else bool(row["needs_review"]),
        summary_uz=row["summary_uz"], review_reasons=[reason for reason in (jload(row["review_reasons"], []) or [])
                        if isinstance(reason, str)],
    ) for row in rows}


def _stale(snapshot_id, latest) -> bool:
    try:
        return latest is not None and snapshot_id is not None and int(snapshot_id) < int(latest)
    except (TypeError, ValueError):
        return False


def item_detail(r: Reader, item_id: str) -> ItemDetail | None:
    row = r.row("""
        SELECT i.*, s.username, s.title AS channel_title, s.category AS channel_category
        FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE i.id = ?
    """, (item_id,))
    if row is None:
        return None
    entities = [EntityOut(type=e["type"], value=e["value"], raw=e["raw"], context=e["context"])
                for e in r.rows("SELECT type, value, raw, context FROM entities WHERE item_id = ? ORDER BY id",
                                (item_id,))]
    snapshots: list[SnapshotOut] = []
    prev_text: str | None = None
    for s in r.rows("""
        SELECT id, version, html, html_sha256, captured_at, page_url, page_path, page_sha256, content_hash, state
        FROM snapshots WHERE item_id = ? ORDER BY version
    """, (item_id,)):
        state = jload(s["state"], {}) or {}
        text = state.get("text")
        snapshots.append(SnapshotOut(
            id=s["id"], version=s["version"], captured_at=timefmt.parse_db_time(s["captured_at"]),
            page_url=s["page_url"], page_path=s["page_path"], page_sha256=s["page_sha256"],
            html_sha256=s["html_sha256"], content_hash=s["content_hash"], html=s["html"] or "", text=text,
            state_media=[m for m in state.get("media") or [] if isinstance(m, dict)],
            diff=word_diff(prev_text, text) if snapshots and prev_text is not None and text is not None else None,
        ))
        prev_text = text
    return ItemDetail(
        id=row["id"], gate=row["gate"], external_ref=row["external_ref"], post_id=row["post_id"], url=row["url"],
        channel=row["username"], channel_title=row["channel_title"], channel_category=row["channel_category"],
        text=row["text"] or "", text_html=row["text_html"], language_hint=row["language_hint"],
        posted_at=timefmt.parse_db_time(row["posted_at"]), fetched_at=timefmt.parse_db_time(row["fetched_at"]),
        last_seen_at=timefmt.parse_db_time(row["last_seen_at"]), views=row["views"],
        author_signature=row["author_signature"], forwarded_from=row["forwarded_from"],
        deleted_at=timefmt.parse_db_time(row["deleted_at"]) if "deleted_at" in row.keys() else None,
        deleted_checked_at=(timefmt.parse_db_time(row["deleted_checked_at"])
                            if "deleted_checked_at" in row.keys() else None),
        is_edited=bool(row["is_edited"]), content_hash=row["content_hash"], analysis_status=row["analysis_status"],
        raw_meta=jload(row["raw_meta"], {}) or {}, media=_media_for(r, [item_id]).get(item_id, []),
        entities=entities, snapshots=snapshots, core=r.core.info(),
    )


def item_status(r: Reader, item_id: str) -> str | None:
    return r.value("SELECT analysis_status FROM items WHERE id = ?", (item_id,))


# --- fetch runs -----------------------------------------------------------------------------


def cycles(r: Reader, limit: int = 20) -> list[CycleInfo]:
    max_id = r.value("SELECT MAX(id) FROM fetch_runs", (), 0)
    rows = r.rows("""
        SELECT cycle_id, MIN(started_at) AS started_at, MAX(finished_at) AS finished_at,
               MAX(COALESCE(finished_at, started_at)) AS last_activity,
               SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running,
               SUM(CASE WHEN mode != 'videos' THEN 1 ELSE 0 END) AS channels,
               COALESCE(SUM(new_count), 0) AS new_count, COALESCE(SUM(edited_count), 0) AS edited_count,
               SUM(CASE WHEN status IN ('error', 'partial') THEN 1 ELSE 0 END) AS error_runs,
               COALESCE(SUM(json_array_length(errors)), 0) AS error_count,
               COALESCE(MAX(CASE WHEN mode != 'videos' THEN mode END), MAX(mode)) AS mode,
               MAX(id) AS last_id
        FROM fetch_runs WHERE id > :floor
        GROUP BY cycle_id ORDER BY last_id DESC LIMIT :limit
    """, {"floor": max_id - limit * 80, "limit": limit})
    out = []
    for c in rows:
        started = timefmt.parse_db_time(c["started_at"])
        finished = timefmt.parse_db_time(c["finished_at"])
        running = bool(c["running"])
        out.append(CycleInfo(
            cycle_id=c["cycle_id"], mode=c["mode"], started_at=started, finished_at=finished,
            last_activity_at=timefmt.parse_db_time(c["last_activity"]), running=running,
            duration_sec=(finished - started).total_seconds() if started and finished and not running else None,
            channels=c["channels"], new_count=c["new_count"], edited_count=c["edited_count"],
            error_runs=c["error_runs"], error_count=c["error_count"],
        ))
    return out


def _errors_text(errors: list) -> str:
    parts = []
    for e in errors:
        if isinstance(e, dict):
            msg = str(e.get("error") or "")
            if e.get("detail"):
                msg += f" ({e['detail']})"
            if e.get("post_id"):
                msg = f"post {e['post_id']}: {msg}"
            elif e.get("post"):
                msg = f"{e['post']}: {msg}"
            parts.append(msg)
        else:
            parts.append(str(e))
    return "; ".join(p for p in parts if p)


def fetch_runs(r: Reader, limit: int = 100) -> list[FetchRunOut]:
    out = []
    for x in r.rows("""
        SELECT id, cycle_id, username, mode, status, started_at, finished_at, pages_fetched, new_count,
               edited_count, unchanged_count, media_stored, errors
        FROM fetch_runs ORDER BY id DESC LIMIT :limit
    """, {"limit": limit}):
        started, finished = timefmt.parse_db_time(x["started_at"]), timefmt.parse_db_time(x["finished_at"])
        out.append(FetchRunOut(
            id=x["id"], cycle_id=x["cycle_id"], username=x["username"], mode=x["mode"], status=x["status"],
            started_at=started, finished_at=finished,
            duration_sec=(finished - started).total_seconds() if started and finished else None,
            pages_fetched=x["pages_fetched"] or 0, new_count=x["new_count"] or 0,
            edited_count=x["edited_count"] or 0, unchanged_count=x["unchanged_count"] or 0,
            media_stored=x["media_stored"] or 0, errors=jload(x["errors"], []) or [],
        ))
    return out


def channel_errors(r: Reader, limit: int = 100) -> list[ChannelErrorOut]:
    out = []
    for x in r.rows("""
        SELECT id, username, status, COALESCE(finished_at, started_at) AS at, errors FROM fetch_runs
        WHERE mode != 'videos' AND (status IN ('error', 'partial', 'skipped', 'aborted')
                                    OR (errors IS NOT NULL AND errors != '[]'))
        ORDER BY id DESC LIMIT :limit
    """, {"limit": limit}):
        out.append(ChannelErrorOut(username=x["username"], at=timefmt.parse_db_time(x["at"]), run_id=x["id"],
                                   status=x["status"],
                                   message=_errors_text(jload(x["errors"], []) or []) or x["status"]))
    return out


def source_errors(r: Reader) -> list[ChannelErrorOut]:
    """Current error state of each channel (sources.last_error), whatever the latest run said."""
    return [ChannelErrorOut(username=x["username"], at=timefmt.parse_db_time(x["last_fetched_at"]), run_id=None,
                            status=x["status"], message=x["last_error"] or x["status"])
            for x in r.rows("""
                SELECT username, status, last_error, last_fetched_at FROM sources
                WHERE status NOT IN ('ok', 'pending') OR last_error IS NOT NULL ORDER BY username
            """)]


def video_queue(r: Reader, limit: int = 200) -> list[VideoOut]:
    clause, params = in_clause(list(VIDEO_QUEUE_STATUSES))
    out = []
    for x in r.rows(f"""
        SELECT m.id, m.item_id, m.status, m.size_bytes, m.duration_sec, m.meta, i.external_ref
        FROM media m JOIN items i ON i.id = m.item_id
        WHERE m.type = 'video' AND m.status IN ({clause})
        ORDER BY CASE m.status WHEN 'failed' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, m.id DESC
        LIMIT :limit
    """, {**params, "limit": limit}):
        meta = jload(x["meta"], {}) or {}
        attempts = meta.get("attempts")
        out.append(VideoOut(
            media_id=x["id"], item_id=x["item_id"], external_ref=x["external_ref"], status=x["status"],
            reason=meta.get("reason"), attempts=int(attempts) if isinstance(attempts, (int, float)) else None,
            downloadable=meta.get("downloadable"), size_bytes=x["size_bytes"], duration_sec=x["duration_sec"],
            checked_at=meta.get("checked_at"), page_url=meta.get("page_url"),
        ))
    return out


def video_counts(r: Reader) -> dict[str, int]:
    return {x[0]: x[1] for x in r.rows("SELECT status, COUNT(*) FROM media WHERE type = 'video' GROUP BY status")}


# --- home page counters ---------------------------------------------------------------------


def queue_counts(r: Reader) -> dict[str, int]:
    return {x[0]: x[1] for x in r.rows("SELECT analysis_status, COUNT(*) FROM items GROUP BY analysis_status")}


def post_counts(r: Reader, today: datetime) -> dict[str, int]:
    # items.fetched_at moves forward on every edit, so a post's first capture is items.fetched_at only
    # while it was never edited; for edited posts it is snapshot version 1.
    t = timefmt.db_time(today)
    row = r.row("""
        SELECT (SELECT COUNT(*) FROM items) AS total,
               (SELECT COUNT(*) FROM items WHERE is_edited = 0 AND fetched_at >= :t)
             + (SELECT COUNT(*) FROM items i JOIN snapshots s ON s.item_id = i.id
                WHERE i.is_edited = 1 AND s.version = 1 AND s.captured_at >= :t) AS new_today,
               (SELECT COUNT(*) FROM items i JOIN snapshots s ON s.item_id = i.id
                WHERE i.is_edited = 1 AND s.version > 1) AS edits_total,
               (SELECT COUNT(*) FROM items i JOIN snapshots s ON s.item_id = i.id
                WHERE i.is_edited = 1 AND s.version > 1 AND s.captured_at >= :t) AS edits_today
    """, {"t": t})
    return dict(row)


def recent_snapshots(r: Reader, limit: int = 10) -> list:
    return r.rows("""
        SELECT s.id, s.item_id, s.version, s.captured_at, i.external_ref
        FROM snapshots s JOIN items i ON i.id = s.item_id ORDER BY s.id DESC LIMIT :limit
    """, {"limit": limit})


def recent_run_errors(r: Reader, limit: int = 10) -> list:
    return r.rows("""
        SELECT id, username, mode, status, COALESCE(finished_at, started_at) AS at, errors FROM fetch_runs
        WHERE status IN ('error', 'partial') ORDER BY id DESC LIMIT :limit
    """, {"limit": limit})


def errors_text(errors) -> str:
    return _errors_text(jload(errors, []) or [])
