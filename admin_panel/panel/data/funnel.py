"""Funnel page: unwatched Telegram names the watched channels lead to (core.db funnel_nodes/edges).

The numbers are the core's: source risks come from yadro.funnel ranking_sources / ranking_risks (run on a
read-only engine with the read-only door reader), the score is rank()'s sum(edge count x source risk)
and who counts as a candidate is yadro.funnel.suggestion_problem, as in `python -m yadro suggest-channels`.
Nodes and edges are read with plain SQL rather than the core's ORM models, so a core.db one migration
behind or ahead of the installed code still shows. The risks run triage over recent posts of sources
without analyses, so a result is kept for CACHE_SECONDS. Nothing is added automatically.
"""

from __future__ import annotations

import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace

import yaml

from panel import timefmt
from panel.data.db import Reader, in_clause, jload
from panel.schemas import FunnelEdgeOut, FunnelNodeOut, FunnelOut
from panel.settings import Settings

CACHE_SECONDS = 120.0
LIMIT = 100
SHARED_KINDS = ("shared_affiliate", "shared_promo", "shared_phone")  # link watched sources only: not ranked

_cache: dict[tuple, tuple[float, FunnelOut]] = {}
_lock = threading.Lock()


def window_days() -> int:
    """funnel.risk_window_days of main_yadro/settings.yaml (read directly: the panel never loads .env)."""
    from yadro.config import SETTINGS_PATH, FunnelSettings

    try:
        raw = yaml.safe_load(SETTINGS_PATH.read_text(encoding="utf-8")) or {}
        return FunnelSettings(**(raw.get("funnel") or {})).risk_window_days
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return FunnelSettings().risk_window_days


def _core_url(path: Path, immutable: bool) -> str:
    return f"sqlite:///file:{path.resolve()}?mode=ro{'&immutable=1' if immutable else ''}&uri=true"


def _door_kw(settings: Settings) -> dict:
    return {"data_dir": settings.door1_data_dir, "database_url": f"sqlite:///{settings.door1_db.resolve()}"}


def source_risks(settings: Settings) -> tuple[dict[int, tuple[float, bool]], list[dict], int]:
    """source id -> (risk, estimated) exactly as the core ranks by; the door's sources; the window."""
    from main_yadro.readers import door1 as door_reader
    from yadro.db.session import make_engine, make_session_factory
    from yadro.funnel import ranking_risks, ranking_sources
    from yadro.knowledge import load_knowledge

    engine = make_engine(_core_url(settings.core_db, settings.read_only))
    try:
        session = make_session_factory(engine)
        kw = _door_kw(settings)
        days = window_days()
        loaded: list = []  # the triage estimate asks once per source: load the knowledge base once

        def knowledge():
            if not loaded:
                loaded.append(load_knowledge(settings.knowledge_dir))
            return loaded[0]

        risks = ranking_risks(session, door_reader, kw, days, knowledge, ranking_sources(session))
        return risks, door_reader.list_sources(**kw), days
    finally:
        engine.dispose()


def _precedent_pages(settings: Settings) -> dict:
    from yadro.precedents import Precedents

    try:
        return {p.key: p for p in Precedents.load(settings.knowledge_dir).active if p.kind == "page"}
    except Exception:  # a broken precedents file must not hide the funnel
        return {}


def rank(settings: Settings, r: Reader, risks: dict, sources: list[dict]) -> list[SimpleNamespace]:
    """yadro.funnel.rank over SQL rows (include_tracked=True)."""
    from yadro.precedents import compact

    signal = "n.signal_posts" if "signal_posts" in r.core_columns("funnel_nodes") else "NULL AS signal_posts"
    nodes = {n["ref"]: n for n in r.rows(f"""
        SELECT n.ref, n.display_name, n.node_type, n.probe_status, n.title, n.counter, n.counter_kind, n.scope,
               n.tracked, {signal} FROM core.funnel_nodes n""")}
    clause, params = in_clause(list(SHARED_KINDS))
    grouped: dict[str, list] = defaultdict(list)
    for e in r.rows(f"SELECT src_source_id, src_username, dst_ref, kind, count FROM core.funnel_edges "
                    f"WHERE kind NOT IN ({clause})", params):
        if e["dst_ref"] in nodes:
            grouped[e["dst_ref"]].append(e)
    by_id = {s["id"]: s for s in sources}
    pages = _precedent_pages(settings)
    out = []
    for ref, es in grouped.items():
        n = nodes[ref]
        score, estimated, cats = 0.0, False, Counter()
        for e in es:
            risk, est = risks.get(e["src_source_id"], (0.0, True))
            score += (e["count"] or 0) * risk
            estimated |= est
            cat = (by_id.get(e["src_source_id"]) or {}).get("category")
            if cat:
                cats[cat] += e["count"] or 0
        p = pages.get(compact(ref)) or (pages.get(compact(n["title"])) if n["title"] else None)
        out.append(SimpleNamespace(
            ref=ref, title=n["title"] or n["display_name"], node_type=n["node_type"], probe_status=n["probe_status"],
            counter=n["counter"], counter_kind=n["counter_kind"], scope=n["scope"], score=round(score, 3),
            edges=sum(e["count"] or 0 for e in es), sources=sorted({e["src_username"] for e in es}),
            kinds=sorted({e["kind"] for e in es}), estimated=estimated,
            category_hint=cats.most_common(1)[0][0] if cats else None,
            precedent=p.to_hit("funnel_node", ref, "exact") if p else None, tracked=bool(n["tracked"]),
            signal_posts=n["signal_posts"]))
    out.sort(key=lambda x: (-x.score, -x.edges, x.ref))
    return out


def _problem(x) -> str | None:
    """Why a channel is not a candidate (None: it is), by the core's own rule when it has one."""
    try:
        from yadro.funnel import suggestion_problem
    except ImportError:
        return None if x.scope != "out_of_scope" else f"scope {x.scope}"
    return suggestion_problem(x)


def _edges(r: Reader, refs: list[str]) -> dict[str, list[FunnelEdgeOut]]:
    if not refs:
        return {}
    clause, params = in_clause(refs)
    out: dict[str, list[FunnelEdgeOut]] = {}
    for e in r.rows(f"""
        SELECT dst_ref, src_username, kind, count, first_seen, last_seen, evidence
        FROM core.funnel_edges WHERE dst_ref IN ({clause}) ORDER BY count DESC, src_username
    """, params):
        evidence = [str(x) for x in (jload(e["evidence"], []) or []) if isinstance(x, (str, int))]
        out.setdefault(e["dst_ref"], []).append(FunnelEdgeOut(
            src_username=e["src_username"], kind=e["kind"], count=e["count"] or 0,
            first_seen=timefmt.parse_db_time(e["first_seen"]), last_seen=timefmt.parse_db_time(e["last_seen"]),
            evidence=evidence))
    return out


def _node(x, edges: dict[str, list[FunnelEdgeOut]], problem: str | None = None) -> FunnelNodeOut:
    return FunnelNodeOut(
        ref=x.ref, title=x.title, node_type=x.node_type, probe_status=x.probe_status, counter=x.counter,
        counter_kind=x.counter_kind, scope=x.scope, score=x.score, edges=x.edges, sources=list(x.sources),
        kinds=list(x.kinds), estimated=x.estimated, category_hint=x.category_hint,
        precedent=x.precedent if isinstance(x.precedent, dict) else None, tracked=x.tracked,
        signal_posts=x.signal_posts, problem=problem, edge_list=edges.get(x.ref, []))


def build(settings: Settings, r: Reader) -> FunnelOut:
    if not (r.core.has_table("funnel_nodes") and r.core.has_table("funnel_edges")):
        return FunnelOut(core=r.core.info(), available=False,
                         message="core.db da funnel jadvallari yo'q (yadro migratsiyasi 0002 dan boshlab).")
    nodes = r.value("SELECT COUNT(*) FROM core.funnel_nodes", (), 0)
    try:
        risks, sources, days = source_risks(settings)
        ranked = rank(settings, r, risks, sources)
    except Exception as e:  # the page still says that the ranking failed, not a 500
        return FunnelOut(core=r.core.info(), available=True, nodes_total=nodes,
                         message=f"Reytingni hisoblab bo'lmadi: {type(e).__name__}: {e}")
    untracked = [x for x in ranked if not x.tracked]
    channels = [(x, _problem(x)) for x in untracked if x.node_type == "channel"]
    groups = {
        "channels": [(x, None) for x, p in channels if p is None],
        "rejected": [(x, p) for x, p in channels if p is not None],
        "unknown": [(x, None) for x in untracked if x.node_type == "unknown" and x.probe_status is None],
        "contacts": [(x, None) for x in untracked if x.node_type in ("group", "user", "bot")],
        "watched": [(x, None) for x in ranked if x.tracked],
    }
    shown = {k: v[:LIMIT] for k, v in groups.items()}
    edges = _edges(r, [x.ref for v in shown.values() for x, _ in v])
    return FunnelOut(
        core=r.core.info(), available=True, nodes_total=nodes, window_days=days,
        totals={k: len(v) for k, v in groups.items()},
        **{k: [_node(x, edges, p) for x, p in v] for k, v in shown.items()},
    )


def get(settings: Settings, r: Reader, max_age: float = CACHE_SECONDS) -> FunnelOut:
    key = (settings.door1_db, settings.core_db, settings.knowledge_dir, settings.read_only)
    with _lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < max_age:
            return hit[1]
    result = build(settings, r)
    with _lock:
        _cache[key] = (time.monotonic(), result)
    return result


def clear_cache() -> None:
    with _lock:
        _cache.clear()
