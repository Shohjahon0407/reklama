"""Page-sized results that combine door1, core and knowledge data. The HTML pages and the JSON API
call the same functions, so both always show the same thing."""

from __future__ import annotations

from panel.data import core, door1
from panel.data.db import Reader
from panel.data.knowledge import KnowledgeView
from panel.schemas import ChannelsOut, CoreInfo, ItemDetail, KnowledgeOut, RunsOut

CHANNEL_SORT_KEYS = {
    "id", "username", "title", "subscribers", "category", "status", "is_active", "last_fetched_at", "total_posts",
    "posts_24h", "last_posted_at", "ad_share", "violation_signals", "scope", "tier",
}


def channels(r: Reader, q: str | None = None, sort: str = "id", desc: bool = False) -> ChannelsOut:
    rows = door1.channels(r)
    scopes = core.source_scopes(r)
    for row in rows:
        found = scopes.get(row.username)
        if found:
            row.scope, row.scope_reasons = found["scope"], found["reasons"]
            row.uz_score, row.foreign_score = found["uz_score"], found["foreign_score"]
    if q:
        needle = q.strip().lstrip("@").casefold()
        rows = [c for c in rows if needle in " ".join(
            filter(None, [c.username, c.title, c.category, c.status])).casefold()]
    if sort not in CHANNEL_SORT_KEYS:
        sort = "id"
    present = [c for c in rows if getattr(c, sort) is not None]
    missing = [c for c in rows if getattr(c, sort) is None]
    present.sort(key=lambda c: (getattr(c, sort).casefold() if isinstance(getattr(c, sort), str)
                                else getattr(c, sort)), reverse=desc)
    return ChannelsOut(core=r.core.info(), channels=present + missing)


def item(r: Reader, item_id: str, view: KnowledgeView) -> ItemDetail | None:
    detail = door1.item_detail(r, item_id)
    if detail is not None and r.core.available:
        detail.analyses, detail.queue_state = core.analyses_for_item(r, item_id, detail.latest_snapshot_id, view)
    return detail


def runs(r: Reader) -> RunsOut:
    available = r.core.available
    return RunsOut(
        core=r.core.info(),
        cycles=door1.cycles(r, limit=20),
        runs=door1.fetch_runs(r, limit=100),
        channel_errors=door1.source_errors(r) + door1.channel_errors(r, limit=100),
        videos=door1.video_queue(r),
        video_counts=door1.video_counts(r),
        core_errors=core.core_errors(r),
        processing=core.processing_items(r),
        analysis_errors=core.analysis_errors(r) if available else [],
    )


def knowledge(r: Reader | None, view: KnowledgeView) -> KnowledgeOut:
    """Rules and sources with signal counts; r is None when door1.db cannot be opened."""
    core_info = r.core.info() if r is not None else CoreInfo(available=False, message="door1.db ochilmadi")
    counts = core.rule_signal_counts(r) if core_info.available else {}
    by_version = core.analyses_by_version(r) if core_info.available else {}
    rules = [rule.model_copy(update={"signal_count": counts.get(rule.id, 0) if core_info.available else None})
             for rule in view.rules]
    return KnowledgeOut(core=core_info, version=view.version, rules=rules, sources=list(view.sources.values()),
                        problems=view.problems, file_errors=view.file_errors, analyses_by_version=by_version,
                        precedents=view.precedents)
