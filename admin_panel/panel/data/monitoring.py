"""Monitoring metrics keyed by the current analysis and original Telegram post."""

from datetime import datetime, timedelta

from panel import timefmt
from panel.data.db import CURRENT_ANALYSES_CTE, Reader, in_clause, jload
from panel.data.door1 import avatar_url, item_cards
from panel.schemas import ScanInfo


def scan_status(r: Reader, lock_checked: bool, parser_pid: int | None) -> tuple[ScanInfo | None, bool]:
    if not r.door_has("scan_cycles", "id"):
        return None, False
    row = r.row("""
        SELECT * FROM scan_cycles
        ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
                 requested_at DESC LIMIT 1
    """)
    queued = bool(r.value("SELECT 1 FROM scan_cycles WHERE status = 'queued' LIMIT 1"))
    if not row:
        return None, queued
    values = dict(row)
    for field in ("requested_at", "started_at", "finished_at"):
        values[field] = timefmt.parse_db_time(values[field])
    scan = ScanInfo.model_validate(values)
    if scan.status == "running" and lock_checked and parser_pid is None:
        scan.status = "interrupted"
        scan.channel = None
        scan.active_posts = 0
    return scan, queued


def _confirmed(r: Reader) -> str:
    return "v.confirmed = 1" if r.core.has_column("violations", "confirmed") else "0 = 1"


def _review_signal(r: Reader) -> str:
    return "COALESCE(v.confirmed, 0) = 0" if r.core.has_column("violations", "confirmed") else "1 = 1"


def _ads(r: Reader, include_scope: bool = False, include_unclassified_confirmed: bool = False) -> str:
    analysis_review = "a.needs_review = 1" if r.core.has_column("analyses", "needs_review") else "0 = 1"
    confirmed_signal = f"EXISTS(SELECT 1 FROM core.violations v WHERE v.analysis_id = a.id AND {_confirmed(r)})"
    ad = "a.is_ad = 1"
    if include_unclassified_confirmed:
        ad = f"({ad} OR (a.is_ad IS NULL AND {confirmed_signal}))"
    return f"""
        WITH {CURRENT_ANALYSES_CTE}, ads AS (
            SELECT a.id AS analysis_id, a.finished_at, i.id AS item_id, i.source_id,
                   {confirmed_signal} AS confirmed,
                   CASE WHEN {analysis_review} OR EXISTS(SELECT 1 FROM core.violations v
                          WHERE v.analysis_id = a.id AND {_review_signal(r)}) THEN 1 ELSE 0 END AS review
            FROM cur JOIN core.analyses a ON a.id = cur.id
            JOIN items i ON i.id = a.item_id AND i.gate = a.gate
            WHERE a.gate = 'telegram' AND {ad} AND {r.core.scope_filter("a", include_scope)}
        )
    """


def channel_counts(r: Reader, since: datetime | None = None, before: datetime | None = None) -> dict:
    if not r.core.available:
        return {}
    where = "AND finished_at >= :since" if since is not None else ""
    params = {"since": timefmt.db_time(since).removesuffix(".000000")} if since is not None else {}
    if before is not None:
        where += " AND finished_at < :before"
        params["before"] = timefmt.db_time(before).removesuffix(".000000")
    return {row["source_id"]: dict(row) for row in r.rows(_ads(r) + f"""
        SELECT source_id, COUNT(*) AS ads, SUM(confirmed) AS confirmed, SUM(review) AS review
        FROM ads WHERE source_id IS NOT NULL {where} GROUP BY source_id
    """, params)}


def confirmed_ad_total(r: Reader) -> int | None:
    if not r.core.has_column("violations", "confirmed"):
        return None
    return r.value(_ads(r) + "SELECT COUNT(*) FROM ads WHERE confirmed = 1", (), 0)


def findings(r: Reader, view, tab: str, channel: str | None, page: int, include_scope: bool,
             since: datetime | None = None, before: datetime | None = None) -> dict:
    result = {"channels": [], "posts": [], "reasons": {}, "page": 1, "more": False, "total": 0}
    if not r.core.available:
        return result
    if tab not in ("confirmed", "review"):
        raise ValueError("unsupported findings tab")
    cte = _ads(r, include_scope, include_unclassified_confirmed=(tab == "confirmed"))
    time_filter = "AND a.finished_at >= :since" if since is not None else ""
    params = {"since": timefmt.db_time(since).removesuffix(".000000")} if since is not None else {}
    if before is not None:
        time_filter += " AND a.finished_at < :before"
        params["before"] = timefmt.db_time(before).removesuffix(".000000")
    avatar = "s.avatar_path" if r.door_has("sources", "avatar_path") else "NULL"
    result["channels"] = [
        {**dict(row), "avatar_url": avatar_url(r, row["avatar_path"])}
        for row in r.rows(cte + f"""
            SELECT s.username, s.title, {avatar} AS avatar_path, COUNT(*) AS count
            FROM ads a JOIN sources s ON s.id = a.source_id
            WHERE a.{tab} = 1 {time_filter} GROUP BY s.id ORDER BY count DESC, s.username
        """, params)
    ]
    if not channel:
        return result
    size = 20
    filters = (f"FROM ads a JOIN sources s ON s.id = a.source_id "
               f"WHERE a.{tab} = 1 AND s.username = :channel {time_filter}")
    params["channel"] = channel
    total = r.value(cte + "SELECT COUNT(*) " + filters, params, 0)
    page = min(max(1, page), max(1, (total + size - 1) // size))
    matches = r.rows(cte + "SELECT a.analysis_id, a.item_id " + filters +
                    " ORDER BY a.finished_at DESC, a.item_id DESC LIMIT :limit OFFSET :offset",
                    {**params, "limit": size, "offset": (page - 1) * size})
    result.update(page=page, more=page * size < total, total=total,
                  posts=item_cards(r, [row["item_id"] for row in matches]))
    if not matches:
        return result

    clause, bound = in_clause([row["analysis_id"] for row in matches])
    signal = _confirmed(r) if tab == "confirmed" else _review_signal(r)
    for row in r.rows(f"""
        SELECT v.* FROM core.violations v
        WHERE v.analysis_id IN ({clause}) AND {signal} ORDER BY v.id
    """, bound):
        refs = [view.citation(x) for x in (jload(row["source_refs"], []) or []) if isinstance(x, str)]
        result["reasons"].setdefault(row["analysis_id"], []).append({
            "id": row["id"], "rule": view.rule_title(row["rule_id"]) or row["rule_id"],
            "explanation": row["explanation"], "refs": refs,
        })
    return result


def weekly_activity(r: Reader, now: datetime) -> list[dict]:
    if not r.core.available:
        return []
    start = timefmt.local(now).date() - timedelta(days=6)
    since = timefmt.db_time(timefmt.day_start_utc(start))
    confirmed = r.core.has_column("violations", "confirmed")
    rows = {row["day"]: row for row in r.rows(_ads(r) + """
        SELECT date(finished_at, '+5 hours') AS day, COUNT(*) AS ads, SUM(confirmed) AS confirmed
        FROM ads WHERE finished_at >= :since GROUP BY day
    """, {"since": since})}
    days = []
    for offset in range(7):
        day = start + timedelta(days=offset)
        data = rows.get(day.isoformat(), {"ads": 0, "confirmed": 0})
        days.append({"day": day.strftime("%d.%m"), "ads": data["ads"],
                     "confirmed": data["confirmed"] if confirmed else None})
    return days
