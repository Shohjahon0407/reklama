"""HTML pages (read-only). Data comes from panel.data; nothing here talks to the databases directly."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from panel import timefmt
from panel.data import compose, core, door1, monitoring
from panel.data.activity import get_home_activity
from panel.data.db import DataUnavailable
from panel.data.knowledge import load_view, next_unverified
from panel.data.status import get_status
from panel.deps import item_filters, open_reader, page_number, settings_of, violation_filters
from panel.schemas import ItemFilters, ViolationFilters
from panel.web import render

router = APIRouter(include_in_schema=False)


@router.get("/")
def home(request: Request, day: date | None = None):
    if day is not None:
        return RedirectResponse(f"/monitoring?day={day.isoformat()}")
    return render(request, "index.html", activity=get_home_activity(settings_of(request)))


@router.get("/monitoring")
def monitoring_page(request: Request, day: date | None = None):
    return _render_monitoring(request, "monitoring.html", day)


@router.get("/partials/status")
def status_partial(request: Request):
    return render(request, "partials/status.html", status=get_status(settings_of(request)))


@router.get("/system-status")
def system_status(request: Request):
    return render(request, "system_status.html", status=get_status(settings_of(request)))


@router.get("/settings")
def settings_page(request: Request):
    return render(request, "settings.html")


def _now(request: Request):
    return settings_of(request).demo_created_at or timefmt.utcnow()


def _bounds(request: Request, period: str, day: date | None):
    today = timefmt.local(_now(request)).date()
    if day is not None:
        day = min(day, today)
        return timefmt.day_start_utc(day), timefmt.day_start_utc(day + timedelta(days=1))
    return (timefmt.day_start_utc(today), None) if period == "today" else (None, None)


def _render_monitoring(request: Request, template: str, day: date | None):
    status = get_status(settings_of(request), max_age=2)
    today = timefmt.local(status.generated_at).date()
    selected_day = min(day, today) if day else today
    ads, confirmed, posts = status.ads_channels_today, status.confirmed_channels_today, status.counters.new_posts_today
    if selected_day != today:
        start, end = _bounds(request, "all", selected_day)
        with open_reader(request) as r:
            counts = monitoring.channel_counts(r, start, end)
            ads = len(counts) if r.core.available else None
            confirmed = (sum(bool(x["confirmed"]) for x in counts.values())
                         if r.core.has_column("violations", "confirmed") else None)
            posts = door1.first_captured_count(r, start, end)
    return render(request, template, status=status, day=selected_day, requested_day=selected_day if day else None,
                  today=today, yesterday=today - timedelta(days=1), ads=ads, confirmed=confirmed, posts=posts)


@router.get("/yadro")
@router.get("/partials/yadro")
def yadro_page(request: Request):
    partial = request.url.path.startswith("/partials/")
    status = get_status(settings_of(request), max_age=2)
    with open_reader(request) as r:
        days = monitoring.weekly_activity(r, _now(request))
        confirmed_ads = monitoring.confirmed_ad_total(r)
    return render(request, "partials/yadro.html" if partial else "yadro.html",
                  status=status, days=days, confirmed_ads=confirmed_ads)


@router.get("/partials/monitoring")
def monitoring_partial(request: Request, day: date | None = None):
    return _render_monitoring(request, "partials/monitoring.html", day)


@router.get("/findings")
def findings_page(request: Request, tab: Literal["confirmed", "review"] = "confirmed",
                  channel: str | None = None, period: Literal["all", "today"] = "all",
                  day: date | None = None, all_scopes: bool = False, page: int = Depends(page_number)):
    view = load_view(settings_of(request).knowledge_dir)
    channel = channel.strip().lstrip("@").lower() if channel else None
    with open_reader(request) as r:
        data = monitoring.findings(r, view, tab, channel, page, all_scopes, *_bounds(request, period, day))
        return render(request, "findings.html", data=data, tab=tab, channel=channel, period=period, day=day,
                      core_info=r.core.info(), can_confirm=r.core.has_column("violations", "confirmed"),
                      all_scopes=all_scopes)


def _channels_context(request: Request, sort: str, direction: str, q: str | None,
                      state: str, result: str, period: str, day: date | None) -> dict:
    with open_reader(request) as r:
        data = compose.channels(r, q=q, sort=sort, desc=direction == "desc")
        categories = door1.channel_categories(r)
        counts = monitoring.channel_counts(r, *_bounds(request, period, day))
        can_confirm = r.core.has_column("violations", "confirmed")
    if state in ("active", "inactive"):
        data.channels = [ch for ch in data.channels if ch.is_active == (state == "active")]
    if result != "all":
        data.channels = [ch for ch in data.channels if counts.get(ch.id, {}).get(result, 0)]
    return {"data": data, "categories": categories, "sort": sort, "dir": direction,
            "q": q or "", "state": state, "result": result, "period": period, "day": day,
            "counts": counts, "can_confirm": can_confirm}


@router.get("/channels")
@router.get("/channels/table")
def channels_page(request: Request, sort: str = "title", dir: str = "asc", q: str | None = None,
                  state: Literal["all", "active", "inactive"] = "all",
                  result: Literal["all", "ads", "confirmed", "review"] = "all",
                  period: Literal["all", "today"] = "all", day: date | None = None):
    template = "partials/channels_table.html" if request.url.path.endswith("/table") else "channels.html"
    return render(request, template, **_channels_context(request, sort, dir, q, state, result, period, day))


def _sources_filters(request: Request, f: ItemFilters, view: str, period: str, day: date | None) -> None:
    if view == "analysed":
        f.completed = True
        f.analysis_since, f.analysis_before = _bounds(request, period, day)
    elif day:
        f.capture_day = min(day, timefmt.local(_now(request)).date())


@router.get("/feed")
def feed(request: Request, f: ItemFilters = Depends(item_filters), page: int = Depends(page_number),
         view: Literal["incoming", "analysed"] = "incoming", period: Literal["all", "today"] = "all", day: date | None = None):
    _sources_filters(request, f, view, period, day)
    with open_reader(request) as r:
        data = door1.items_page(r, f, page, with_message=True)
        channels = door1.channel_usernames(r)
        categories = core.analysis_categories(r) if r.core.available else []
    return render(request, "feed.html", data=data, channels=channels, categories=categories, source_view=view, period=period, day=day)


@router.get("/feed/new")
def feed_new(request: Request, f: ItemFilters = Depends(item_filters), after: str = "",
             view: Literal["incoming", "analysed"] = "incoming", period: Literal["all", "today"] = "all", day: date | None = None):
    """Message cards newer than `after`, with the next cursor in X-Feed-Cursor."""
    _sources_filters(request, f, view, period, day)
    with open_reader(request) as r:
        rows, cursor = door1.items_after(r, f, after, with_message=True)
    resp = render(request, "partials/feed_new.html", rows=rows)
    resp.headers["X-Feed-Cursor"] = cursor or ""
    return resp


@router.get("/items/{item_id}")
def item_page(request: Request, item_id: str):
    view = load_view(settings_of(request).knowledge_dir)
    with open_reader(request) as r:
        item = compose.item(r, item_id, view)
    if item is None:
        return render(request, "error.html", status_code=404, message=f"Post topilmadi: {item_id}")
    return render(request, "item.html", item=item, view=view)


@router.get("/violations")
def violations_page(request: Request, f: ViolationFilters = Depends(violation_filters),
                    page: int = Depends(page_number)):
    view = load_view(settings_of(request).knowledge_dir)
    with open_reader(request) as r:
        data = core.violation_page(r, f, view, page) if r.core.available else None
        options = core.violation_filter_options(r) if r.core.available else {}
        channels = door1.channel_usernames(r)
        core_info = r.core.info()
        scope_filtering = r.core.has_column("analyses", "scope")
    return render(request, "violations.html", data=data, options=options, channels=channels, core=core_info,
                  filters=f, scope_filtering=scope_filtering)


@router.get("/runs")
def runs_page(request: Request):
    with open_reader(request) as r:
        data = compose.runs(r)
    return render(request, "runs.html", data=data)


@router.get("/costs")
def costs_page(request: Request):
    with open_reader(request) as r:
        data = core.costs(r) if r.core.available else None
        core_info = r.core.info()
    return render(request, "costs.html", data=data, core=core_info)


def _knowledge(request: Request):
    view = load_view(settings_of(request).knowledge_dir)
    try:
        with open_reader(request) as r:
            return view, compose.knowledge(r, view)
    except DataUnavailable:
        return view, compose.knowledge(None, view)


@router.get("/rules")
def rules_page(request: Request):
    view, data = _knowledge(request)
    return render(request, "rules.html", data=data)


@router.get("/sources")
def sources_page(request: Request, ok: str | None = None):
    view, data = _knowledge(request)
    return render(request, "sources.html", data=data, just_verified=view.sources.get(ok or ""),
                  next_ref=next_unverified(view))


@router.get("/sources/{ref:path}")
def source_page(request: Request, ref: str, ok: str | None = None):
    view = load_view(settings_of(request).knowledge_dir)
    source = view.sources.get(ref)
    if source is None:
        return render(request, "error.html", status_code=404, message=f"Manba topilmadi: {ref}")
    refs = list(view.sources)
    pos = refs.index(ref)
    return render(request, "source.html", source=source, view=view, just_verified=view.sources.get(ok or ""),
                  prev_ref=refs[pos - 1] if pos > 0 else None,
                  next_ref=refs[pos + 1] if pos + 1 < len(refs) else None,
                  next_unverified=next_unverified(view, after=ref), position=pos + 1, count=len(refs))
