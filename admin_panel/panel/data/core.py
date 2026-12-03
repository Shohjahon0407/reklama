"""core.db (analysis results), read through the "core" schema attached to the door1 connection.

Every SQL statement the panel runs against core.db lives here. Callers check r.core.available
first; functions here assume the schema passed the check in panel.data.db.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta

from panel import timefmt
from panel.data import evidence as evidence_data
from panel.data.db import CURRENT_ANALYSES_CTE, OUT_OF_SCOPE, Reader, in_clause, jload
from panel.data.door1 import GATE, media_by_sha
from panel.data.knowledge import KnowledgeView
from panel.schemas import (
    AnalysisErrorOut,
    AnalysisOut,
    ApiCallOut,
    ChunkOut,
    CoreErrorOut,
    CostRow,
    CostRunOut,
    CostsOut,
    QueueStateOut,
    RegistryCheckOut,
    RuleStat,
    ViolationFilters,
    ViolationOut,
    ViolationPage,
    ViolationRow,
)

STALE_CLAIM = timedelta(minutes=30)  # yadro settings.yaml queue.stale_minutes


def _bool(v) -> bool | None:
    return None if v is None else bool(v)


def _opt(row, key: str):
    """A column added by a later core migration; None on an older core.db."""
    return row[key] if key in row.keys() else None


def _dict(value) -> dict:
    found = jload(value, {})
    return found if isinstance(found, dict) else {}


def _str(value) -> str | None:
    return None if value is None else str(value)


def _str_list(value) -> list[str]:
    return [str(x) for x in (jload(value, []) or []) if x is not None]


# --- one post -------------------------------------------------------------------------------


def analyses_for_item(r: Reader, item_id: str, latest_snapshot_id: int | None,
                      view: KnowledgeView) -> tuple[list[AnalysisOut], QueueStateOut | None]:
    rows = r.rows("SELECT * FROM core.analyses WHERE gate = ? AND item_id = ? ORDER BY id DESC", (GATE, item_id))
    qs = r.row("SELECT * FROM core.queue_state WHERE gate = ? AND item_id = ?", (GATE, item_id))
    queue_state = None if qs is None else QueueStateOut(
        attempts=qs["attempts"] or 0, last_error=qs["last_error"],
        claimed_at=timefmt.parse_db_time(qs["claimed_at"]), next_attempt_at=timefmt.parse_db_time(qs["next_attempt_at"]),
        snapshot_id=qs["snapshot_id"], last_analysis_id=qs["last_analysis_id"])
    if not rows:
        return [], queue_state
    ids = [a["id"] for a in rows]
    clause, params = in_clause(ids)
    images = media_by_sha(r, item_id)
    chunks: dict[int, list[ChunkOut]] = {}
    for c in r.rows(f"SELECT * FROM core.chunks WHERE analysis_id IN ({clause}) ORDER BY analysis_id, ord", params):
        chunks.setdefault(c["analysis_id"], []).append(ChunkOut(
            id=c["id"], ord=c["ord"], source_id=c["source_id"], kind=c["kind"], text=c["text"] or "",
            visual_description=c["visual_description"], language=c["language"], media_sha256=c["media_sha256"],
            frame_index=c["frame_index"],
            media_url=images.get(c["media_sha256"]) if c["kind"] == "image" else None,
        ))
    violations: dict[int, list[ViolationOut]] = {}
    for v in r.rows(f"SELECT * FROM core.violations WHERE analysis_id IN ({clause}) ORDER BY analysis_id, id",
                    params):
        refs = [x for x in (jload(v["source_refs"], []) or []) if isinstance(x, str)]
        violations.setdefault(v["analysis_id"], []).append(ViolationOut(
            id=v["id"], rule_id=v["rule_id"], rule_title=view.rule_title(v["rule_id"]), category=v["category"],
            severity=v["severity"], severity_base=v["severity_base"], confidence=v["confidence"] or 0.0,
            explanation=v["explanation"], evidence_quote=v["evidence_quote"] or "",
            evidence_source=v["evidence_source"], matched_source=v["matched_source"],
            verified_evidence=bool(v["verified_evidence"]), match_method=v["match_method"],
            match_score=v["match_score"], match_start=v["match_start"], match_end=v["match_end"],
            matched_text=v["matched_text"], source_refs=[view.ref(x) for x in refs],
            source_verified=bool(v["source_verified"]), fine_ref=view.ref(v["fine_ref"]),
            registry_check_ids=[x for x in (jload(v["registry_check_ids"], []) or []) if isinstance(x, int)],
            needs_review=_bool(_opt(v, "needs_review")), confirmed=_bool(_opt(v, "confirmed")),
        ))
    registry: dict[int, list[RegistryCheckOut]] = {}
    for g in r.rows(f"SELECT * FROM core.registry_checks WHERE analysis_id IN ({clause}) ORDER BY id", params):
        registry.setdefault(g["analysis_id"], []).append(RegistryCheckOut(
            id=g["id"], entity_type=g["entity_type"], entity_value=g["entity_value"], registry=g["registry"],
            matched=bool(g["matched"]), match_method=g["match_method"], score=g["score"],
            details=_dict(g["match_details"]), result=_opt(g, "result"), key_type=_opt(g, "key_type"),
            confidence=_opt(g, "confidence"), needs_review=_bool(_opt(g, "needs_review")),
            service=_opt(g, "service"), matched_row=_dict(_opt(g, "matched_row")) or None,
            registry_fetched_at=_str(_opt(g, "registry_fetched_at")),
            registry_sha256=_str(_opt(g, "registry_sha256"))))
    calls: dict[int, list[ApiCallOut]] = {}
    for c in r.rows(f"""
        SELECT id, analysis_id, stage, provider, model, status, from_cache, tokens_in, tokens_out, thinking_tokens,
               cost_usd, duration_ms, error, created_at
        FROM core.api_calls WHERE analysis_id IN ({clause}) ORDER BY id
    """, params):
        calls.setdefault(c["analysis_id"], []).append(ApiCallOut(
            id=c["id"], stage=c["stage"], provider=c["provider"], model=c["model"], status=c["status"],
            from_cache=bool(c["from_cache"]), tokens_in=c["tokens_in"] or 0, tokens_out=c["tokens_out"] or 0,
            thinking_tokens=c["thinking_tokens"] or 0, cost_usd=c["cost_usd"] or 0.0, duration_ms=c["duration_ms"],
            error=c["error"], created_at=timefmt.parse_db_time(c["created_at"])))
    evidence = evidence_data.for_analyses(r, ids, r.core_db.parent)
    out = []
    for a in rows:
        try:
            stale = (latest_snapshot_id is not None and a["evidence_snapshot_id"] is not None
                     and int(a["evidence_snapshot_id"]) < latest_snapshot_id)
        except (TypeError, ValueError):
            stale = False
        out.append(AnalysisOut(
            id=a["id"], item_id=a["item_id"], gate=a["gate"], evidence_snapshot_id=a["evidence_snapshot_id"],
            trigger=a["trigger"], status=a["status"], started_at=timefmt.parse_db_time(a["started_at"]),
            finished_at=timefmt.parse_db_time(a["finished_at"]), is_ad=_bool(a["is_ad"]),
            ad_confidence=a["ad_confidence"], categories=jload(a["categories"], []) or [],
            advertiser_guess=a["advertiser_guess"], risk_level=a["risk_level"], risk_score=a["risk_score"],
            summary_uz=a["summary_uz"], combined_text=a["combined_text"],
            language_stats=jload(a["language_stats"], {}) or {}, media_not_analyzed=bool(a["media_not_analyzed"]),
            media_gaps=jload(a["media_gaps"], []) or [], prefilter=jload(a["prefilter"], {}) or {},
            candidate_rules=jload(a["candidate_rules"], []) or [],
            dropped_violations=jload(a["dropped_violations"], []) or [], stages=jload(a["stages"], {}) or {},
            rules_version=a["rules_version"], pipeline_version=a["pipeline_version"],
            models=jload(a["models"], {}) or {}, cost_usd=a["cost_usd"] or 0.0, tokens_in=a["tokens_in"] or 0,
            tokens_out=a["tokens_out"] or 0, cache_read_tokens=a["cache_read_tokens"] or 0,
            duration_ms=a["duration_ms"], error=a["error"],
            triage_tier=_opt(a, "triage_tier"), triage_score=_opt(a, "triage_score"),
            triage_reasons=_str_list(_opt(a, "triage_reasons")), triage_control=_bool(_opt(a, "triage_control")),
            scope=_opt(a, "scope"),
            precedent_hits=[h for h in (jload(_opt(a, "precedent_hits"), []) or []) if isinstance(h, dict)],
            needs_review=_bool(_opt(a, "needs_review")), review_reasons=_str_list(_opt(a, "review_reasons")),
            advertiser=_dict(_opt(a, "advertiser")) or None,
            evidence=evidence.get(a["id"], []),
            chunks=chunks.get(a["id"], []), violations=violations.get(a["id"], []),
            registry_checks=registry.get(a["id"], []), api_calls=calls.get(a["id"], []), stale=stale,
        ))
    return out, queue_state


# --- violations -----------------------------------------------------------------------------


def _violation_where(r: Reader, f: ViolationFilters) -> tuple[str, dict]:
    where, params = [r.core.scope_filter("a", f.all_scopes)], {}
    if f.category:
        where.append("v.category = :category")
        params["category"] = f.category
    if f.rule:
        where.append("v.rule_id = :rule")
        params["rule"] = f.rule
    if f.severity:
        where.append("v.severity = :severity")
        params["severity"] = f.severity
    if f.verified == "yes":
        where.append("v.verified_evidence = 1")
    elif f.verified == "no":
        where.append("v.verified_evidence = 0")
    v3 = r.core.has_column("violations", "confirmed")
    if f.confirmed == "yes":
        where.append("v.confirmed = 1" if v3 else "0 = 1")
    elif f.confirmed == "no":
        where.append("v.confirmed = 0" if v3 else "0 = 1")
    elif f.confirmed == "unset" and v3:
        where.append("v.confirmed IS NULL AND v.needs_review IS NULL")
    if f.needs_review:
        where.append("v.needs_review = 1" if v3 else "0 = 1")
    if f.channel:
        where.append("s.username = :channel")
        params["channel"] = f.channel.strip().lstrip("@").lower()
    if f.date_from:
        where.append("COALESCE(i.posted_at, a.finished_at) >= :dfrom")
        params["dfrom"] = timefmt.db_time(timefmt.day_start_utc(f.date_from))
    if f.date_to:
        where.append("COALESCE(i.posted_at, a.finished_at) < :dto")
        params["dto"] = timefmt.db_time(timefmt.day_start_utc(f.date_to + timedelta(days=1)))
    return ("WHERE " + " AND ".join(where)) if where else "", params


_VIOLATION_FROM = """
    FROM core.violations v
    JOIN cur ON cur.id = v.analysis_id
    JOIN core.analyses a ON a.id = v.analysis_id
    LEFT JOIN items i ON i.id = a.item_id AND i.gate = a.gate
    LEFT JOIN sources s ON s.id = i.source_id
"""


def violation_page(r: Reader, f: ViolationFilters, view: KnowledgeView, page: int = 1,
                   per_page: int = 100) -> ViolationPage:
    where, params = _violation_where(r, f)
    total = r.value(f"WITH {CURRENT_ANALYSES_CTE} SELECT COUNT(*) {_VIOLATION_FROM} {where}", params, 0)
    pages = max(1, math.ceil(total / per_page))
    page = min(max(1, page), pages)
    scope_col = "a.scope" if r.core.has_column("analyses", "scope") else "NULL"
    v3_cols = ("v.confirmed, v.needs_review" if r.core.has_column("violations", "confirmed")
               else "NULL AS confirmed, NULL AS needs_review")
    rows = r.rows(f"""
        WITH {CURRENT_ANALYSES_CTE}
        SELECT v.id, v.analysis_id, a.item_id, a.finished_at, v.rule_id, v.category, v.severity, v.confidence,
               v.verified_evidence, v.source_verified, substr(v.evidence_quote, 1, 160) AS quote_head,
               i.external_ref, i.posted_at, s.username, {scope_col} AS scope, {v3_cols}
        {_VIOLATION_FROM} {where}
        ORDER BY COALESCE(i.posted_at, a.finished_at) DESC, v.id DESC LIMIT :limit OFFSET :offset
    """, {**params, "limit": per_page, "offset": (page - 1) * per_page})
    out = [ViolationRow(
        id=x["id"], analysis_id=x["analysis_id"], item_id=x["item_id"], external_ref=x["external_ref"],
        channel=x["username"], posted_at=timefmt.parse_db_time(x["posted_at"]),
        analysed_at=timefmt.parse_db_time(x["finished_at"]), rule_id=x["rule_id"],
        rule_title=view.rule_title(x["rule_id"]), category=x["category"], severity=x["severity"],
        confidence=x["confidence"] or 0.0, verified_evidence=bool(x["verified_evidence"]),
        source_verified=bool(x["source_verified"]), quote_head=x["quote_head"] or "", scope=x["scope"],
        confirmed=_bool(x["confirmed"]), needs_review=_bool(x["needs_review"]),
    ) for x in rows]
    return ViolationPage(core=r.core.info(), filters=f, rows=out, total=total, page=page, per_page=per_page,
                         pages=pages, stats=rule_stats(r, view, f.all_scopes))


def rule_stats(r: Reader, view: KnowledgeView, all_scopes: bool = False) -> list[RuleStat]:
    confirmed = ("SUM(CASE WHEN v.confirmed = 1 THEN 1 ELSE 0 END)" if r.core.has_column("violations", "confirmed")
                 else "0")
    return [RuleStat(rule_id=x["rule_id"], rule_title=view.rule_title(x["rule_id"]), total=x["total"],
                     unverified=x["unverified"], confirmed=x["confirmed"] or 0)
            for x in r.rows(f"""
                WITH {CURRENT_ANALYSES_CTE}
                SELECT v.rule_id, COUNT(*) AS total,
                       SUM(CASE WHEN v.verified_evidence = 0 THEN 1 ELSE 0 END) AS unverified,
                       {confirmed} AS confirmed
                FROM core.violations v JOIN cur ON cur.id = v.analysis_id
                JOIN core.analyses a ON a.id = v.analysis_id
                WHERE {r.core.scope_filter("a", all_scopes)}
                GROUP BY v.rule_id ORDER BY total DESC, v.rule_id
            """)]


def rule_signal_counts(r: Reader, all_scopes: bool = False) -> dict[str, int]:
    return {x["rule_id"]: x["total"] for x in r.rows(f"""
        WITH {CURRENT_ANALYSES_CTE}
        SELECT v.rule_id, COUNT(*) AS total FROM core.violations v JOIN cur ON cur.id = v.analysis_id
        JOIN core.analyses a ON a.id = v.analysis_id
        WHERE {r.core.scope_filter("a", all_scopes)}
        GROUP BY v.rule_id
    """)}


def violation_filter_options(r: Reader) -> dict[str, list[str]]:
    return {
        "categories": [x[0] for x in r.rows("SELECT DISTINCT category FROM core.violations ORDER BY 1")],
        "rules": [x[0] for x in r.rows("SELECT DISTINCT rule_id FROM core.violations ORDER BY 1")],
        "severities": [x[0] for x in r.rows("SELECT DISTINCT severity FROM core.violations ORDER BY 1")],
    }


def analysis_categories(r: Reader) -> list[str]:
    return [x[0] for x in r.rows(f"""
        WITH {CURRENT_ANALYSES_CTE}
        SELECT DISTINCT je.value FROM cur JOIN core.analyses a ON a.id = cur.id, json_each(a.categories) je
        ORDER BY 1
    """)]


def analyses_by_version(r: Reader) -> dict[str, int]:
    return {x[0] or "—": x[1] for x in r.rows(f"""
        WITH {CURRENT_ANALYSES_CTE}
        SELECT a.rules_version, COUNT(*) FROM cur JOIN core.analyses a ON a.id = cur.id
        GROUP BY a.rules_version ORDER BY 2 DESC
    """)}


# --- home page ------------------------------------------------------------------------------


def counters(r: Reader, today: datetime) -> dict:
    """Home page numbers over current analyses; out_of_scope ones are left out and counted apart."""
    t = timefmt.db_time(today)
    in_scope = r.core.scope_filter("a")
    row = r.row(f"""
        WITH {CURRENT_ANALYSES_CTE},
        cv AS (SELECT v.analysis_id, COUNT(*) AS n, SUM(v.verified_evidence) AS nv
               FROM core.violations v JOIN cur ON cur.id = v.analysis_id GROUP BY v.analysis_id)
        SELECT COUNT(*) AS analysed,
               COALESCE(SUM(CASE WHEN a.is_ad = 1 THEN 1 ELSE 0 END), 0) AS ads_total,
               COALESCE(SUM(CASE WHEN a.is_ad = 1 AND a.finished_at >= :t THEN 1 ELSE 0 END), 0) AS ads_today,
               COALESCE(SUM(CASE WHEN cv.n > 0 THEN 1 ELSE 0 END), 0) AS flagged_total,
               COALESCE(SUM(CASE WHEN cv.n > 0 AND a.finished_at >= :t THEN 1 ELSE 0 END), 0) AS flagged_today,
               COALESCE(SUM(CASE WHEN cv.nv > 0 THEN 1 ELSE 0 END), 0) AS flagged_verified_total
        FROM cur JOIN core.analyses a ON a.id = cur.id LEFT JOIN cv ON cv.analysis_id = a.id
        WHERE {in_scope}
    """, {"t": t})
    out_of_scope = None
    if r.core.has_column("analyses", "scope"):
        out_of_scope = r.value(f"""
            WITH {CURRENT_ANALYSES_CTE}
            SELECT COUNT(*) FROM cur JOIN core.analyses a ON a.id = cur.id WHERE a.scope = '{OUT_OF_SCOPE}'
        """, (), 0)
    needs_review = confirmed = None
    if r.core.has_column("analyses", "needs_review"):
        needs_review = r.value(f"""
            WITH {CURRENT_ANALYSES_CTE}
            SELECT COUNT(*) FROM cur JOIN core.analyses a ON a.id = cur.id WHERE a.needs_review = 1 AND {in_scope}
        """, (), 0)
    if r.core.has_column("violations", "confirmed"):
        confirmed = r.value(f"""
            WITH {CURRENT_ANALYSES_CTE}
            SELECT COUNT(DISTINCT a.id) FROM cur JOIN core.analyses a ON a.id = cur.id
            JOIN core.violations v ON v.analysis_id = a.id WHERE v.confirmed = 1 AND {in_scope}
        """, (), 0)
    risk = {x[0] or "—": x[1] for x in r.rows(f"""
        WITH {CURRENT_ANALYSES_CTE}
        SELECT a.risk_level, COUNT(*) FROM cur JOIN core.analyses a ON a.id = cur.id
        WHERE {in_scope} GROUP BY a.risk_level
    """)}
    categories = {x[0]: x[1] for x in r.rows(f"""
        WITH {CURRENT_ANALYSES_CTE}
        SELECT v.category, COUNT(*) FROM core.violations v JOIN cur ON cur.id = v.analysis_id
        JOIN core.analyses a ON a.id = v.analysis_id
        WHERE {in_scope} GROUP BY v.category ORDER BY 2 DESC
    """)}
    cost = r.row("""
        SELECT COALESCE(SUM(cost_usd), 0) AS total,
               COALESCE(SUM(CASE WHEN created_at >= :t THEN cost_usd ELSE 0 END), 0) AS today,
               COALESCE(SUM(tokens_in + tokens_out + thinking_tokens), 0) AS tokens_total,
               COALESCE(SUM(CASE WHEN created_at >= :t THEN tokens_in + tokens_out + thinking_tokens ELSE 0 END), 0)
                   AS tokens_today
        FROM core.api_calls
    """, {"t": t})
    return {**dict(row), "out_of_scope": out_of_scope, "needs_review": needs_review, "confirmed": confirmed,
            "risk": risk, "categories": categories,
            **{f"cost_{k}": cost[k] for k in cost.keys()}}


def source_scopes(r: Reader) -> dict[str, dict]:
    """username -> the core's jurisdiction verdict for the channel (core.db source_scope, migration 0002)."""
    if not r.core.has_table("source_scope"):
        return {}
    return {x["username"]: {"scope": x["scope"], "uz_score": x["uz_score"], "foreign_score": x["foreign_score"],
                            "reasons": _str_list(x["reasons"])}
            for x in r.rows("""
                SELECT username, scope, uz_score, foreign_score, reasons FROM core.source_scope WHERE gate = :gate
            """, {"gate": GATE})}


def cost_runs(r: Reader, limit: int = 50) -> list[CostRunOut]:
    if not r.core.has_table("costs"):
        return []
    return [CostRunOut(
        id=x["id"], trigger=x["trigger"], started_at=timefmt.parse_db_time(x["started_at"]),
        finished_at=timefmt.parse_db_time(x["finished_at"]), items=x["items"] or 0, api_calls=x["api_calls"] or 0,
        tokens_in=x["tokens_in"] or 0, tokens_out=x["tokens_out"] or 0, cached_tokens=x["cached_tokens"] or 0,
        cost_usd=x["cost_usd"] or 0.0, by_stage=jload(x["by_stage"], {}) or {}, by_model=jload(x["by_model"], {}) or {},
        note=x["note"],
    ) for x in r.rows("SELECT * FROM core.costs ORDER BY id DESC LIMIT :limit", {"limit": limit})]


def running_analysis_count(con: sqlite3.Connection, now: datetime, gate: str | None = None) -> int:
    return con.execute("""
        SELECT COUNT(DISTINCT a.item_id)
        FROM core.analyses a JOIN main.items i ON i.id = a.item_id AND i.gate = a.gate
        WHERE a.status = 'running' AND a."trigger" = 'queue' AND i.analysis_status = 'processing'
          AND a.started_at >= :since AND (:gate IS NULL OR a.gate = :gate)
    """, {"since": timefmt.db_time(now - STALE_CLAIM), "gate": gate}).fetchone()[0]


def yadro_activity(r: Reader, now: datetime) -> dict:
    last = r.row("""
        SELECT id, item_id, status, finished_at FROM core.analyses
        WHERE finished_at IS NOT NULL AND "trigger" NOT IN ('eval', 'dry') ORDER BY finished_at DESC LIMIT 1
    """)
    err = r.row("""
        SELECT id, item_id, finished_at, error FROM core.analyses
        WHERE status = 'error' AND "trigger" NOT IN ('eval', 'dry') ORDER BY id DESC LIMIT 1
    """)
    stale = r.value("""
        SELECT COUNT(*) FROM items i JOIN core.queue_state q ON q.gate = i.gate AND q.item_id = i.id
        WHERE i.analysis_status = 'processing' AND q.claimed_at IS NOT NULL AND q.claimed_at < :t
    """, {"t": timefmt.db_time(now - STALE_CLAIM)}, 0)
    deferred = r.row("""
        SELECT COUNT(*) AS n, MIN(q.next_attempt_at) AS next_at
        FROM items i JOIN core.queue_state q ON q.gate = i.gate AND q.item_id = i.id
        WHERE i.analysis_status = 'pending' AND q.last_error LIKE 'Gemini: %' AND q.next_attempt_at > :now
    """, {"now": timefmt.db_time(now)})
    return {
        "running": running_analysis_count(r.con, now),
        "last_finished_at": timefmt.parse_db_time(last["finished_at"]) if last else None,
        "last_analysis_id": last["id"] if last else None,
        "last_item_id": last["item_id"] if last else None,
        "last_error_at": timefmt.parse_db_time(err["finished_at"]) if err else None,
        "last_error": err["error"] if err else None,
        "last_error_item_id": err["item_id"] if err else None,
        "stale_processing": stale,
        "gemini_deferred": deferred["n"] if deferred else 0,
        "gemini_next_at": timefmt.parse_db_time(deferred["next_at"]) if deferred else None,
    }


def recent_analyses(r: Reader, limit: int = 10) -> list:
    scope = "a.scope" if r.core.has_column("analyses", "scope") else "NULL"
    return r.rows(f"""
        SELECT a.id, a.item_id, a.status, a.finished_at, a.risk_level, a.is_ad, a.error, i.external_ref,
               {scope} AS scope,
               (SELECT COUNT(*) FROM core.violations v WHERE v.analysis_id = a.id) AS nv
        FROM core.analyses a LEFT JOIN items i ON i.id = a.item_id AND i.gate = a.gate
        WHERE a.finished_at IS NOT NULL AND a.status IN ('done', 'error') AND a."trigger" NOT IN ('eval', 'dry')
        ORDER BY a.id DESC LIMIT :limit
    """, {"limit": limit})


# --- errors ---------------------------------------------------------------------------------


def _queue_rows(r: Reader, status: str, limit: int) -> list[CoreErrorOut]:
    queue = "LEFT JOIN core.queue_state q ON q.gate = i.gate AND q.item_id = i.id" if r.core.available else ""
    cols = ("q.attempts, q.last_error, q.next_attempt_at, q.claimed_at" if r.core.available
            else "NULL AS attempts, NULL AS last_error, NULL AS next_attempt_at, NULL AS claimed_at")
    return [CoreErrorOut(
        item_id=x["id"], external_ref=x["external_ref"], channel=x["username"], analysis_status=x["analysis_status"],
        attempts=x["attempts"], last_error=x["last_error"], next_attempt_at=timefmt.parse_db_time(x["next_attempt_at"]),
        claimed_at=timefmt.parse_db_time(x["claimed_at"]),
    ) for x in r.rows(f"""
        SELECT i.id, i.external_ref, i.analysis_status, s.username, {cols}
        FROM items i LEFT JOIN sources s ON s.id = i.source_id {queue}
        WHERE i.analysis_status = :status ORDER BY i.fetched_at DESC LIMIT :limit
    """, {"status": status, "limit": limit})]


def core_errors(r: Reader, limit: int = 200) -> list[CoreErrorOut]:
    return _queue_rows(r, "error", limit)


def processing_items(r: Reader, limit: int = 200) -> list[CoreErrorOut]:
    return _queue_rows(r, "processing", limit)


def analysis_errors(r: Reader, limit: int = 50) -> list[AnalysisErrorOut]:
    return [AnalysisErrorOut(id=x["id"], item_id=x["item_id"], trigger=x["trigger"],
                             finished_at=timefmt.parse_db_time(x["finished_at"]), error=x["error"])
            for x in r.rows("""
                SELECT id, item_id, "trigger", finished_at, error FROM core.analyses
                WHERE status = 'error' ORDER BY id DESC LIMIT :limit
            """, {"limit": limit})]


# --- costs ----------------------------------------------------------------------------------


def _cost_rows(r: Reader, key_sql: str, joins: str = "", order: str = "cost_usd DESC", limit: int = 200):
    return [CostRow(key=str(x["k"] if x["k"] is not None else "—"), calls=x["calls"], cache_hits=x["hits"] or 0,
                    tokens_in=x["tin"] or 0, tokens_out=x["tout"] or 0, cost_usd=x["cost_usd"] or 0.0)
            for x in r.rows(f"""
                SELECT {key_sql} AS k, COUNT(*) AS calls, SUM(c.from_cache) AS hits, SUM(c.tokens_in) AS tin,
                       SUM(c.tokens_out + c.thinking_tokens) AS tout, SUM(c.cost_usd) AS cost_usd
                FROM core.api_calls c {joins}
                GROUP BY k ORDER BY {order} LIMIT {int(limit)}
            """)]


def costs(r: Reader, now: datetime | None = None) -> CostsOut:
    now = now or timefmt.utcnow()
    t = timefmt.db_time(timefmt.today_start_utc(now))
    totals = r.row("""
        SELECT COUNT(*) AS calls, COALESCE(SUM(cost_usd), 0) AS total,
               COALESCE(SUM(CASE WHEN created_at >= :t THEN cost_usd ELSE 0 END), 0) AS today
        FROM core.api_calls
    """, {"t": t})
    cur = r.row(f"""
        WITH {CURRENT_ANALYSES_CTE}
        SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN a.is_ad = 1 THEN 1 ELSE 0 END), 0) AS ads,
               AVG(a.cost_usd) AS avg_all, AVG(CASE WHEN a.is_ad = 1 THEN a.cost_usd END) AS avg_ads
        FROM cur JOIN core.analyses a ON a.id = cur.id
    """)
    return CostsOut(
        core=r.core.info(), runs=cost_runs(r), total_usd=totals["total"], today_usd=totals["today"],
        calls=totals["calls"],
        by_day=_cost_rows(r, f"date(c.created_at, '{timefmt.SQL_LOCAL_OFFSET}')", order="k DESC", limit=90),
        by_model=_cost_rows(r, "c.provider || ' / ' || c.model"),
        by_stage=_cost_rows(r, "c.stage"),
        by_trigger=_cost_rows(r, "COALESCE(a.\"trigger\", 'tahlilsiz')",
                              joins="LEFT JOIN core.analyses a ON a.id = c.analysis_id"),
        analyses=cur["n"], ads=cur["ads"], avg_per_analysis_usd=cur["avg_all"], avg_per_ad_analysis_usd=cur["avg_ads"],
        cost_per_found_ad_usd=(totals["total"] / cur["ads"]) if cur["ads"] else None,
    )
