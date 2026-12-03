"""Daily digest (YADRO v3, section 6): what happened in a time window, read from core.db and door1.db.

Sections: new high/medium cases by category, the channels with most of them, posts their channels
deleted, channels the funnel suggests watching (a proposal for a person: nothing is added), costs and
the door queue. Analyses of out_of_scope sources are left out, as in `stats`. Every value shown comes
from the databases or the knowledge base; the renderers only format and escape.

Rendered as Markdown, as a standalone HTML page (inline CSS, nothing loaded from the network) or as a
Telegram message in the Bot API's HTML subset, which send_telegram() posts in chunks.
"""

from __future__ import annotations

import html
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import case, func, select
from sqlalchemy.orm import selectinload, sessionmaker

from yadro import funnel
from yadro.config import Settings
from yadro.db.models import Analysis, ApiCall, Cost, EvidenceIndex, FunnelEdge, SourceScope, Violation
from yadro.knowledge import SEVERITY_ORDER, Knowledge, KnowledgeError, load_knowledge
from yadro.precedents import Precedents

log = logging.getLogger(__name__)

RISKY = ("high", "medium")
LEVELS = ("high", "medium", "low", "none")
OUT_OF_SCOPE = "out_of_scope"
NOT_CURRENT = ("eval", "dry")  # triggers the current_analyses view leaves out
EXAMPLES_PER_CATEGORY = 5
TOP_CHANNELS = 10
TOP_SUGGESTIONS = 10
MAX_DELETED = 20
MAX_RUNS = 10
TITLE_CHARS = 60
IN_CHUNK = 500  # ids per IN (...) list
QUEUE_ORDER = ("pending", "processing", "done", "error")
SUGGEST_LABEL = "taklif (odam tasdiqlaydi)"
TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_LIMIT = 4000  # the Bot API takes up to 4096 characters per message
CHUNK_PAUSE_SEC = 1.0  # Telegram asks for about one message per second in a chat
MAX_RETRY_AFTER_SEC = 30
BOT_TOKEN = re.compile(r"\d+:[A-Za-z0-9_-]+")
DURATION = re.compile(r"(\d+)\s*([mhdw])")
UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _chunked(values: list, size: int = IN_CHUNK) -> Iterator[list]:
    for n in range(0, len(values), size):
        yield values[n:n + size]


def parse_since(value: str, now: datetime | None = None) -> datetime:
    """'24h', '90m', '7d', '2w' back from now, or an ISO date/time (UTC unless it carries an offset)."""
    now = _aware(now or utcnow())
    text = (value or "").strip()
    m = DURATION.fullmatch(text.lower())
    if m:
        if int(m.group(1)) <= 0:
            raise ValueError(f"--since {value!r}: davr musbat bo'lishi kerak")
        return now - timedelta(**{UNITS[m.group(2)]: int(m.group(1))})
    try:
        since = _aware(datetime.fromisoformat(text))
    except ValueError:
        raise ValueError(f"--since {value!r}: 24h, 7d, 90m, 2w yoki ISO sana (2026-12-01) kerak") from None
    if since >= now:
        raise ValueError(f"--since {value!r}: kelajakdagi vaqt")
    return since


def window_label(since: datetime, until: datetime) -> str:
    minutes = max(int((until - since).total_seconds() // 60), 0)
    if minutes and minutes % (24 * 60) == 0:
        return f"{minutes // (24 * 60)}d"
    if minutes and minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def since_label(value: str, since: datetime, until: datetime) -> str:
    """The window as the user wrote it ('24h'), or measured when it was a date."""
    text = (value or "").strip().lower()
    m = DURATION.fullmatch(text)
    return f"{int(m.group(1))}{m.group(2)}" if m else window_label(since, until)


# --- data ---------------------------------------------------------------------------------------

@dataclass
class Case:
    """One high/medium analysis: the post, its channel and the violation that set the level."""

    analysis_id: int
    item_id: str
    risk_level: str
    category: str
    finished_at: datetime | None
    rule_id: str | None = None
    rule_title: str | None = None
    needs_review: bool = False
    channel: str | None = None
    channel_title: str | None = None
    url: str | None = None
    deleted: bool = False


@dataclass
class CategoryGroup:
    code: str
    title: str | None
    high: int = 0
    medium: int = 0
    examples: list[Case] = field(default_factory=list)

    @property
    def count(self) -> int:
        return self.high + self.medium


@dataclass
class ChannelRow:
    username: str
    title: str | None
    high: int
    medium: int
    analysed: int  # current analyses of the channel finished in the window

    @property
    def risky(self) -> int:
        return self.high + self.medium


@dataclass
class DeletedPost:
    item_id: str
    url: str | None
    channel: str | None
    channel_title: str | None
    deleted_at: datetime | None
    risk_level: str | None  # of the post's current analysis, if it has one
    evidence: bool  # an evidence package was built for the post


@dataclass
class SuggestedChannel:
    ref: str
    title: str | None
    subscribers: int | None
    score: float
    estimated: bool  # some source risk is a triage estimate, not analyses
    edges: int
    sources: list[str]
    kinds: list[str]
    new: bool  # first linked from a watched channel inside the window
    first_seen: datetime | None
    category_hint: str | None  # category of the watched channels that link it
    precedent: str | None  # name of the fined company or page the channel matches


@dataclass
class ModelCost:
    model: str
    calls: int
    cache_hits: int
    errors: int
    cost_usd: float


@dataclass
class RunCost:
    id: int
    trigger: str
    started_at: datetime | None
    items: int
    api_calls: int
    cost_usd: float


@dataclass
class Costs:
    calls: int = 0
    cache_hits: int = 0
    cost_usd: float = 0.0
    by_model: list[ModelCost] = field(default_factory=list)
    runs: list[RunCost] = field(default_factory=list)  # the latest MAX_RUNS
    run_count: int = 0
    runs_cost_usd: float = 0.0


@dataclass
class Digest:
    since: datetime
    until: datetime
    label: str
    gate: str
    levels: dict[str, int]  # risk level -> current analyses finished in the window (in scope)
    categories: list[CategoryGroup]
    needs_review: int
    out_of_scope: int  # analyses in the window left out
    channels: list[ChannelRow]
    deleted: list[DeletedPost]
    deleted_total: int
    deleted_out_of_scope: int
    suggestions: list[SuggestedChannel]
    suggestions_total: int  # unwatched in-scope channels in the whole ranking
    suggestions_new: int  # of those, first linked inside the window
    costs: Costs
    queue: dict[str, int]

    @property
    def high(self) -> int:
        return self.levels.get("high", 0)

    @property
    def medium(self) -> int:
        return self.levels.get("medium", 0)

    @property
    def analysed(self) -> int:
        return sum(self.levels.values())


# --- building -----------------------------------------------------------------------------------

def _current_ids(gate: str):
    """Ids of every item's latest done analysis: the current_analyses view as a subquery."""
    return (select(func.max(Analysis.id))
            .where(Analysis.gate == gate, Analysis.status == "done", Analysis.trigger.notin_(NOT_CURRENT))
            .group_by(Analysis.item_id))


def _out_of_scope_sources(session_factory: sessionmaker, gate: str) -> set[str]:
    with session_factory() as s:
        return {u.lower() for u in s.scalars(select(SourceScope.username)
                                             .where(SourceScope.gate == gate, SourceScope.scope == OUT_OF_SCOPE))}


def top_violation(violations: list[Violation], stages: dict | None,
                  weights: dict[str, float]) -> Violation | None:
    """The violation that set the risk level: the FRAUD_INVEST rule when scoring raised the level,
    otherwise the verified one with the highest weight x confidence (unverified ones never count)."""
    verified = [v for v in violations if v.verified_evidence]
    scoring = (stages or {}).get("scoring") or {}
    if scoring.get("boosted_to"):
        rule = str(scoring.get("reason") or "").split(" ")[0]
        for v in verified:
            if v.rule_id == rule:
                return v
    if not verified:
        return None
    return max(verified, key=lambda v: (weights.get(v.severity, 0) * (v.confidence or 0.0),
                                        SEVERITY_ORDER.get(v.severity, 0), -v.id))


def _cases(session_factory: sessionmaker, ids: list[int], know: Knowledge | None,
           weights: dict[str, float]) -> list[Case]:
    out = []
    with session_factory() as s:
        for part in _chunked(ids):
            rows = s.scalars(select(Analysis).where(Analysis.id.in_(part))
                             .options(selectinload(Analysis.violations))).all()
            for a in rows:
                top = top_violation(list(a.violations), a.stages, weights)
                category = top.category if top else ((a.categories or [None])[0] or "OTHER")
                rule = know.rules.get(top.rule_id) if (know and top) else None
                out.append(Case(
                    analysis_id=a.id, item_id=a.item_id, risk_level=a.risk_level, category=category,
                    finished_at=_aware(a.finished_at), rule_id=top.rule_id if top else None,
                    rule_title=rule.title if rule else None,
                    needs_review=bool(a.needs_review) or any(v.needs_review for v in a.violations),
                ))
    return out


def _group(cases: list[Case], know: Knowledge | None) -> list[CategoryGroup]:
    groups: dict[str, CategoryGroup] = {}
    members: dict[str, list[Case]] = {}
    for c in cases:
        if c.category not in groups:
            info = know.categories.get(c.category) if know else None
            groups[c.category] = CategoryGroup(c.category, info.title if info else None)
            members[c.category] = []
        g = groups[c.category]
        if c.risk_level == "high":
            g.high += 1
        else:
            g.medium += 1
        members[c.category].append(c)
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    for code, g in groups.items():
        ordered = sorted(members[code], key=lambda c: (RISKY.index(c.risk_level),
                                                       -(c.finished_at or oldest).timestamp(), -c.analysis_id))
        g.examples = ordered[:EXAMPLES_PER_CATEGORY]
    return sorted(groups.values(), key=lambda g: (-g.count, -g.high, g.code))


def _fill_posts(groups: list[CategoryGroup], reader, kw: dict) -> None:
    examples = [c for g in groups for c in g.examples]
    records = reader.item_records([c.item_id for c in examples], **kw) if examples else {}
    for c in examples:
        r = records.get(c.item_id) or {}
        c.channel, c.channel_title, c.url = r.get("username"), r.get("title"), r.get("url")
        c.deleted = r.get("deleted_at") is not None


def _channels(rows: list, item_src: dict[str, int], by_id: dict[int, dict]) -> list[ChannelRow]:
    counts: dict[int, list[int]] = {}
    for r in rows:
        src_id = item_src.get(r.item_id)
        if src_id is None:
            continue
        c = counts.setdefault(src_id, [0, 0, 0])
        c[2] += 1
        if r.risk_level == "high":
            c[0] += 1
        elif r.risk_level == "medium":
            c[1] += 1
    out = []
    for src_id, (high, medium, analysed) in counts.items():
        src = by_id.get(src_id) or {}
        if high + medium and src.get("username"):
            out.append(ChannelRow(src["username"], src.get("title"), high, medium, analysed))
    out.sort(key=lambda c: (-c.risky, -c.high, c.username.lower()))
    return out[:TOP_CHANNELS]


def _deleted(session_factory: sessionmaker, reader, kw: dict, gate: str, since: datetime, until: datetime,
             foreign: set[str]) -> tuple[list[DeletedPost], int]:
    rows = [r for r in reader.deleted_items(since=since, **kw) if r["deleted_at"] is None or r["deleted_at"] <= until]
    if not rows:
        return [], 0
    current: dict[str, tuple[str | None, str | None]] = {}
    packaged: set[str] = set()
    with session_factory() as s:
        for part in _chunked([r["id"] for r in rows]):
            current.update({item_id: (level, scope) for item_id, level, scope in s.execute(
                select(Analysis.item_id, Analysis.risk_level, Analysis.scope)
                .where(Analysis.id.in_(_current_ids(gate)), Analysis.item_id.in_(part)))})
            packaged |= set(s.scalars(select(EvidenceIndex.item_id)
                                      .where(EvidenceIndex.gate == gate, EvidenceIndex.item_id.in_(part))))
    out, left_out = [], 0
    for r in rows:
        level, scope = current.get(r["id"], (None, None))
        if scope == OUT_OF_SCOPE or (r.get("username") or "").lower() in foreign:
            left_out += 1
            continue
        out.append(DeletedPost(r["id"], r.get("url"), r.get("username"), r.get("title"), _aware(r["deleted_at"]),
                               level, r["id"] in packaged))
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    out.sort(key=lambda p: (p.risk_level not in RISKY, RISKY.index(p.risk_level) if p.risk_level in RISKY else 0,
                            -(p.deleted_at or oldest).timestamp()))
    return out, left_out


def _first_linked(session_factory: sessionmaker, refs: list[str]) -> dict[str, datetime]:
    """ref -> time of the earliest post of a watched channel that links it (ranking edges only)."""
    shared = list(funnel.SHARED_KINDS.values())
    out: dict[str, datetime] = {}
    with session_factory() as s:
        for part in _chunked(refs):
            for ref, at in s.execute(select(FunnelEdge.dst_ref, func.min(FunnelEdge.first_seen))
                                     .where(FunnelEdge.dst_ref.in_(part), FunnelEdge.kind.notin_(shared))
                                     .group_by(FunnelEdge.dst_ref)):
                if at is not None:
                    out[ref] = _aware(at)
    return out


def _suggestions(settings: Settings, session_factory: sessionmaker, reader, kw: dict, sources: list[dict],
                 risks: dict[int, tuple[float, bool]] | None, gate: str, since: datetime,
                 until: datetime) -> tuple[list[SuggestedChannel], int, int]:
    """Unwatched channels ranked as `suggest-channels` ranks them, the ones first linked inside the
    window first. -> (rows, channels in the ranking, new ones)."""
    if risks is None:
        risks = funnel.source_risks(session_factory, sources, lambda ids: reader.item_sources(ids, **kw),
                                    settings.funnel.risk_window_days, gate=gate, now=until)
    ranked = funnel.rank(session_factory, sources, risks, Precedents.load(settings.knowledge_dir))
    channels = [x for x in ranked if x.node_type == "channel" and x.scope != OUT_OF_SCOPE]
    if not channels:
        return [], 0, 0
    first = _first_linked(session_factory, [x.ref for x in channels])
    new = {x.ref for x in channels if x.ref in first and since <= first[x.ref] <= until}
    ordered = [x for x in channels if x.ref in new] + [x for x in channels if x.ref not in new]
    return [SuggestedChannel(
        ref=x.ref, title=x.title, subscribers=x.counter if x.counter_kind in (None, "subscribers") else None,
        score=x.score, estimated=x.estimated, edges=x.edges, sources=x.sources, kinds=x.kinds, new=x.ref in new,
        first_seen=first.get(x.ref), category_hint=x.category_hint, precedent=(x.precedent or {}).get("name"),
    ) for x in ordered[:TOP_SUGGESTIONS]], len(channels), len(new)


def _costs(session_factory: sessionmaker, since: datetime, until: datetime) -> Costs:
    with session_factory() as s:
        rows = s.execute(select(ApiCall.model, func.count(),
                                func.sum(case((ApiCall.from_cache.is_(True), 1), else_=0)),
                                func.sum(case((ApiCall.status != "ok", 1), else_=0)),
                                func.coalesce(func.sum(ApiCall.cost_usd), 0.0))
                         .where(ApiCall.created_at >= since, ApiCall.created_at <= until)
                         .group_by(ApiCall.model)).all()
        runs = s.scalars(select(Cost).where(Cost.started_at >= since, Cost.started_at <= until)
                         .order_by(Cost.id)).all()
    by_model = sorted((ModelCost(m, int(n), int(hits or 0), int(err or 0), float(usd or 0.0))
                       for m, n, hits, err, usd in rows), key=lambda x: (-x.cost_usd, x.model))
    return Costs(
        calls=sum(x.calls for x in by_model), cache_hits=sum(x.cache_hits for x in by_model),
        cost_usd=sum(x.cost_usd for x in by_model), by_model=by_model,
        runs=[RunCost(r.id, r.trigger, _aware(r.started_at), r.items, r.api_calls, r.cost_usd or 0.0)
              for r in runs[-MAX_RUNS:]],
        run_count=len(runs), runs_cost_usd=sum(r.cost_usd or 0.0 for r in runs),
    )


def knowledge_or_none(settings: Settings) -> Knowledge | None:
    """The knowledge base, or None when it does not load: the digest then shows rule and category
    codes without their titles instead of failing."""
    try:
        return load_knowledge(settings.knowledge_dir)
    except KnowledgeError as e:
        log.warning("digest: knowledge base not loaded (%s); rule and category titles are left out", e)
        return None


_LOAD = object()


def build_digest(settings: Settings, session_factory: sessionmaker, reader, kw: dict, since: datetime,
                 now: datetime | None = None, *, knowledge: Knowledge | None = _LOAD,
                 risks: dict[int, tuple[float, bool]] | None = None, gate: str = "telegram",
                 label: str | None = None) -> Digest:
    """Everything the digest shows for the window [since, now]. Reads only: core.db through
    session_factory, the door through `reader` (main_yadro.readers.door1) with `kw`.

    knowledge: loaded from settings when not given; None shows codes without titles.
    risks: source id -> (risk, estimated) for the channel suggestions, as `suggest-channels` computes
    them; without it the funnel's source risks are used with no triage estimate."""
    until = _aware(now or utcnow())
    since = _aware(since)
    know = knowledge_or_none(settings) if knowledge is _LOAD else knowledge
    sources = reader.list_sources(**kw)
    by_id = {s["id"]: s for s in sources}
    foreign = _out_of_scope_sources(session_factory, gate)
    with session_factory() as s:
        window = s.execute(select(Analysis.id, Analysis.item_id, Analysis.risk_level, Analysis.scope)
                           .where(Analysis.id.in_(_current_ids(gate)), Analysis.finished_at >= since,
                                  Analysis.finished_at <= until)).all()
    item_src = reader.item_sources([r.item_id for r in window], **kw) if window else {}
    kept, left_out = [], 0
    for r in window:
        username = (by_id.get(item_src.get(r.item_id)) or {}).get("username") or ""
        if r.scope == OUT_OF_SCOPE or username.lower() in foreign:
            left_out += 1
        else:
            kept.append(r)
    levels = Counter(r.risk_level or "none" for r in kept)
    cases = _cases(session_factory, [r.id for r in kept if r.risk_level in RISKY], know,
                   settings.scoring.weights)
    groups = _group(cases, know)
    _fill_posts(groups, reader, kw)
    deleted, deleted_left_out = _deleted(session_factory, reader, kw, gate, since, until, foreign)
    suggestions, ranked, new = _suggestions(settings, session_factory, reader, kw, sources, risks, gate, since,
                                            until)
    return Digest(
        since=since, until=until, label=label or window_label(since, until), gate=gate,
        levels={**{k: levels[k] for k in LEVELS if levels.get(k)}, **{k: v for k, v in levels.items()
                                                                       if k not in LEVELS}},
        categories=groups, needs_review=sum(c.needs_review for c in cases), out_of_scope=left_out,
        channels=_channels(kept, item_src, by_id), deleted=deleted[:MAX_DELETED], deleted_total=len(deleted),
        deleted_out_of_scope=deleted_left_out, suggestions=suggestions, suggestions_total=ranked,
        suggestions_new=new, costs=_costs(session_factory, since, until), queue=reader.status_counts(**kw),
    )


# --- shared formatting --------------------------------------------------------------------------

def _ts(dt: datetime | None) -> str:
    return _aware(dt).strftime("%Y-%m-%d %H:%M") if dt else "-"


def _usd(value: float) -> str:
    return f"${value:.4f}"


def _int(value: int | None) -> str:
    return f"{value:,}".replace(",", " ") if value is not None else "-"


def _short(text: str | None, limit: int = TITLE_CHARS) -> str:
    one_line = " ".join(str(text or "").split())
    return one_line if len(one_line) <= limit else one_line[:limit - 1].rstrip() + "…"


def safe_url(url: str | None) -> str | None:
    """An http(s) link with every character that could end a Markdown/HTML link percent-encoded;
    None for any other scheme (javascript:, data:, ...)."""
    if not url:
        return None
    text = str(url).strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    parts = urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    return quote(text, safe=":/?#@!$&'*+,;=%-._~")


def channel_url(username: str | None) -> str | None:
    return f"https://t.me/{quote(username, safe='')}" if username else None


def post_label(url: str | None, item_id: str) -> str:
    """'kunuz/101758' for a t.me post link, else the item id."""
    for prefix in ("https://t.me/s/", "https://t.me/"):
        if url and url.startswith(prefix):
            return url[len(prefix):]
    return item_id


def _levels_text(d: Digest) -> str:
    return ", ".join(f"{k} {v}" for k, v in d.levels.items()) or "-"


def _queue_text(queue: dict[str, int]) -> str:
    order = [k for k in QUEUE_ORDER if k in queue] + sorted(k for k in queue if k not in QUEUE_ORDER)
    return " · ".join(f"{k} {_int(queue[k])}" for k in order) or "-"


def _case_notes(c: Case) -> list[str]:
    notes = []
    if c.needs_review:
        notes.append("⚑ ko'rib chiqish kerak")
    if c.deleted:
        notes.append("post o'chirilgan")
    return notes


def _deleted_notes(p: DeletedPost) -> list[str]:
    notes = [f"xavf: {p.risk_level}" if p.risk_level else "tahlil yo'q"]
    if p.evidence:
        notes.append("dalil paketi bor")
    return notes


def _score(x: SuggestedChannel) -> str:
    return f"{'≈' if x.estimated else ''}{x.score:.2f}"


def _suggestion_notes(x: SuggestedChannel) -> list[str]:
    notes = [f"ball {_score(x)}", f"{x.edges} ta havola ({', '.join(x.kinds)})"]
    if x.subscribers is not None:
        notes.insert(0, f"{_int(x.subscribers)} obunachi")
    if x.new:
        notes.insert(0, "yangi")
    if x.category_hint:
        notes.append(f"manba toifasi: {x.category_hint}")
    if x.precedent:
        notes.append(f"⚑ jarimaga tortilgan: {x.precedent}")
    return notes


def _suggest_intro(d: Digest) -> str:
    return (f"Reytingda {d.suggestions_total} ta kanal, oynada birinchi marta bog'langani {d.suggestions_new} ta; "
            "yangilari avval, keyin ball bo'yicha ('≈' — manba xavfi triage bo'yicha taxmin):")


def summary_line(d: Digest) -> str:
    return (f"high {d.high}, medium {d.medium}; ko'rib chiqish {d.needs_review}; o'chirilgan {d.deleted_total}; "
            f"taklif {d.suggestions_total} (yangi {d.suggestions_new}); "
            f"xarajat {_usd(d.costs.cost_usd)} ({d.costs.calls} chaqiruv)")


# --- Markdown -----------------------------------------------------------------------------------

_MD_SPECIAL = re.compile(r"([\\`*_\[\]()#|!~])")


def md(text) -> str:
    """One line of inert Markdown: <, > and & become entities (no raw HTML gets through to a viewer),
    link and emphasis characters are backslash-escaped."""
    return _MD_SPECIAL.sub(r"\\\1", html.escape(" ".join(str(text).split()), quote=False))


def _md_link(label: str, url: str | None) -> str:
    target = safe_url(url)
    return f"[{md(label)}]({target})" if target else md(label)


def _md_case(c: Case) -> str:
    rule = md(c.rule_id or "-") + (f" — {md(c.rule_title)}" if c.rule_title else "")
    parts = [f"**{c.risk_level}**", _md_link(post_label(c.url, c.item_id), c.url),
             _md_link("@" + c.channel, channel_url(c.channel)) if c.channel else "-", rule]
    return " · ".join(parts + [md(n) for n in _case_notes(c)])


def render_md(d: Digest) -> str:
    out = [f"# Kundalik digest: {_ts(d.until)} UTC", "",
           f"- Davr: {_ts(d.since)} — {_ts(d.until)} UTC ({md(d.label)})",
           f"- Oynada tugagan joriy tahlillar: {d.analysed} ({md(_levels_text(d))})",
           f"- Yangi high/medium: {d.high + d.medium} (high {d.high}, medium {d.medium}); "
           f"ko'rib chiqish kerak: {d.needs_review}"]
    if d.out_of_scope:
        out.append(f"- out\\_of\\_scope manbalar hisobga olinmadi: {d.out_of_scope} ta tahlil")
    out += ["", "## Yangi high/medium holatlar (kategoriya bo'yicha)", ""]
    if not d.categories:
        out += ["Oynada yangi high/medium holat yo'q.", ""]
    for g in d.categories:
        title = f" — {md(g.title)}" if g.title else ""
        out += [f"### {md(g.code)}{title}: {g.count} (high {g.high}, medium {g.medium})", ""]
        out += [f"- {_md_case(c)}" for c in g.examples]
        if g.count > len(g.examples):
            out.append(f"- … yana {g.count - len(g.examples)} ta")
        out.append("")

    out += ["## Eng ko'p buzgan kanallar", ""]
    if d.channels:
        out += ["| # | Kanal | Nom | high | medium | jami | tahlil |", "|---:|---|---|---:|---:|---:|---:|"]
        out += [f"| {n} | {_md_link('@' + c.username, channel_url(c.username))} | {md(_short(c.title)) or '-'} | "
                f"{c.high} | {c.medium} | {c.risky} | {c.analysed} |" for n, c in enumerate(d.channels, 1)]
    else:
        out.append("Oynada high/medium holatli kanal yo'q.")
    out.append("")

    out += [f"## O'chirilgan postlar: {d.deleted_total}", ""]
    if d.deleted_out_of_scope:
        out += [f"out\\_of\\_scope manbalarniki hisobga olinmadi: {d.deleted_out_of_scope} ta.", ""]
    if not d.deleted:
        out.append("Oynada kanal o'chirgan post qayd etilmadi.")
    for p in d.deleted:
        channel = _md_link("@" + p.channel, channel_url(p.channel)) if p.channel else "-"
        out.append(" · ".join([f"- {_ts(p.deleted_at)}", _md_link(post_label(p.url, p.item_id), p.url), channel]
                              + [md(n) for n in _deleted_notes(p)]))
    if d.deleted_total > len(d.deleted):
        out.append(f"- … yana {d.deleted_total - len(d.deleted)} ta")
    out.append("")

    out += [f"## Yangi taklif qilingan kanallar — {SUGGEST_LABEL}", "",
            "Avtomatik qo'shilmaydi; qo'shish buyruqlari: `python -m yadro suggest-channels`.", ""]
    if d.suggestions:
        out += [md(_suggest_intro(d)), ""]
        for n, x in enumerate(d.suggestions, 1):
            out.append(" · ".join([f"{n}. {_md_link('@' + x.ref, channel_url(x.ref))}", md(_short(x.title) or "-")]
                                  + [md(t) for t in _suggestion_notes(x)]
                                  + [f"manbalar: {md(', '.join(x.sources))}"]))
    else:
        out.append("Taklif yo'q (voronka bo'sh: `python -m yadro funnel rebuild`, keyin `funnel probe`).")
    out.append("")

    c = d.costs
    out += ["## Xarajat (ro'yxat narxida)", "",
            f"API chaqiruvlar: {c.calls} (keshdan {c.cache_hits}), jami {_usd(c.cost_usd)}.", ""]
    if c.by_model:
        out += ["| Model | Chaqiruv | Keshdan | Xato | $ |", "|---|---:|---:|---:|---:|"]
        out += [f"| {md(m.model)} | {m.calls} | {m.cache_hits} | {m.errors} | {_usd(m.cost_usd)} |"
                for m in c.by_model]
        out.append("")
    out.append(f"Ishga tushirishlar (costs): {c.run_count}, jami {_usd(c.runs_cost_usd)}.")
    if c.run_count > len(c.runs):
        out.append(f"Oxirgi {len(c.runs)} tasi:")
    out += [f"- #{r.id} {md(r.trigger)} {_ts(r.started_at)}: {r.items} tahlil, {r.api_calls} chaqiruv, "
            f"{_usd(r.cost_usd)}" for r in c.runs]
    out += ["", f"## Navbat ({md(d.gate)})", "", md(_queue_text(d.queue)), ""]
    return "\n".join(out)


# --- HTML ---------------------------------------------------------------------------------------

_CSS = """
:root { color-scheme: light dark; --fg: #1c2230; --muted: #5d6679; --bg: #ffffff; --card: #f5f7fa;
  --line: #dde1e8; --link: #1a56b8; --high: #b42318; --medium: #a15c07; }
@media (prefers-color-scheme: dark) { :root { --fg: #e4e7ee; --muted: #9aa3b4; --bg: #12161e; --card: #1b212c;
  --line: #2c3444; --link: #8fb4ff; --high: #ff8577; --medium: #f5b342; } }
* { box-sizing: border-box; }
body { margin: 0 auto; max-width: 1000px; padding: 24px 16px 48px; background: var(--bg); color: var(--fg);
  font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
h1 { font-size: 24px; margin: 0 0 4px; } h2 { font-size: 18px; margin: 32px 0 8px; }
h3 { font-size: 15px; margin: 16px 0 6px; } p { margin: 6px 0; }
a { color: var(--link); } .muted { color: var(--muted); } .note { color: var(--muted); font-size: 13px; }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; margin: 16px 0; }
.kpi { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; }
.kpi b { display: block; font-size: 22px; } .kpi span { color: var(--muted); font-size: 13px; }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--muted); font-weight: 600; } td.n, th.n { text-align: right; white-space: nowrap; }
.lvl-high { color: var(--high); font-weight: 600; } .lvl-medium { color: var(--medium); font-weight: 600; }
code { background: var(--card); padding: 1px 4px; border-radius: 4px; }
"""


def h(text) -> str:
    return html.escape(str(text), quote=True)


def _h_link(label: str, url: str | None) -> str:
    target = safe_url(url)
    return f'<a href="{h(target)}" rel="noopener noreferrer">{h(label)}</a>' if target else h(label)


def _h_table(head: list[str], rows: list[list[str]], numeric: set[int] = frozenset()) -> str:
    """Cells are already escaped HTML."""
    th = "".join(f'<th{" class=n" if n in numeric else ""}>{c}</th>' for n, c in enumerate(head))
    body = "".join("<tr>" + "".join(f'<td{" class=n" if n in numeric else ""}>{c}</td>' for n, c in enumerate(r))
                   + "</tr>" for r in rows)
    return f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def _h_level(level: str | None) -> str:
    return f'<span class="lvl-{h(level)}">{h(level)}</span>' if level in RISKY else h(level or "-")


def render_html(d: Digest) -> str:
    kpis = [("high", d.high), ("medium", d.medium), ("ko'rib chiqish kerak", d.needs_review),
            ("o'chirilgan post", d.deleted_total), ("yangi taklif", d.suggestions_new),
            ("xarajat", _usd(d.costs.cost_usd))]
    body = ["<h1>Kundalik digest</h1>",
            f'<p class="muted">{h(_ts(d.since))} — {h(_ts(d.until))} UTC · {h(d.label)} · '
            f"oynada tugagan joriy tahlillar: {d.analysed} ({h(_levels_text(d))})</p>",
            '<div class="kpis">' + "".join(f"<div class=kpi><b>{h(v)}</b><span>{h(k)}</span></div>" for k, v in kpis)
            + "</div>"]
    if d.out_of_scope:
        body.append(f'<p class="note">out_of_scope manbalar hisobga olinmadi: {d.out_of_scope} ta tahlil.</p>')

    body.append("<h2>Yangi high/medium holatlar (kategoriya bo'yicha)</h2>")
    if not d.categories:
        body.append("<p>Oynada yangi high/medium holat yo'q.</p>")
    for g in d.categories:
        title = f" — {h(g.title)}" if g.title else ""
        body.append(f"<h3>{h(g.code)}{title}: {g.count} <span class=muted>(high {g.high}, medium {g.medium})"
                    "</span></h3>")
        rows = [[_h_level(c.risk_level), _h_link(post_label(c.url, c.item_id), c.url),
                 _h_link("@" + c.channel, channel_url(c.channel)) if c.channel else "-",
                 f"<code>{h(c.rule_id or '-')}</code>" + (f" {h(c.rule_title)}" if c.rule_title else ""),
                 h(", ".join(_case_notes(c)))] for c in g.examples]
        body.append(_h_table(["Xavf", "Post", "Kanal", "Qoida", "Izoh"], rows))
        if g.count > len(g.examples):
            body.append(f'<p class="note">… yana {g.count - len(g.examples)} ta</p>')

    body.append("<h2>Eng ko'p buzgan kanallar</h2>")
    if d.channels:
        body.append(_h_table(["#", "Kanal", "Nom", "high", "medium", "jami", "tahlil"], [
            [str(n), _h_link("@" + c.username, channel_url(c.username)), h(_short(c.title) or "-"), str(c.high),
             str(c.medium), str(c.risky), str(c.analysed)] for n, c in enumerate(d.channels, 1)], {0, 3, 4, 5, 6}))
    else:
        body.append("<p>Oynada high/medium holatli kanal yo'q.</p>")

    body.append(f"<h2>O'chirilgan postlar: {d.deleted_total}</h2>")
    if d.deleted_out_of_scope:
        body.append(f'<p class="note">out_of_scope manbalarniki hisobga olinmadi: {d.deleted_out_of_scope} ta.</p>')
    if d.deleted:
        body.append(_h_table(["O'chirilgan (UTC)", "Post", "Kanal", "Holat"], [
            [h(_ts(p.deleted_at)), _h_link(post_label(p.url, p.item_id), p.url),
             _h_link("@" + p.channel, channel_url(p.channel)) if p.channel else "-",
             h(", ".join(_deleted_notes(p)))] for p in d.deleted]))
        if d.deleted_total > len(d.deleted):
            body.append(f'<p class="note">… yana {d.deleted_total - len(d.deleted)} ta</p>')
    else:
        body.append("<p>Oynada kanal o'chirgan post qayd etilmadi.</p>")

    body.append(f"<h2>Yangi taklif qilingan kanallar — {h(SUGGEST_LABEL)}</h2>")
    body.append('<p class="note">Avtomatik qo\'shilmaydi; qo\'shish buyruqlari: '
                "<code>python -m yadro suggest-channels</code>.</p>")
    if d.suggestions:
        body.append(f"<p>{h(_suggest_intro(d))}</p>")
        body.append(_h_table(["#", "Kanal", "Nom", "Obunachi", "Ball", "Havola", "Manbalar", "Izoh"], [
            [str(n), _h_link("@" + x.ref, channel_url(x.ref)), h(_short(x.title) or "-"), h(_int(x.subscribers)),
             h(_score(x)), h(f"{x.edges} ({', '.join(x.kinds)})"), h(", ".join(x.sources)),
             h(", ".join(t for t in (("yangi" if x.new else ""),
                                     (f"manba toifasi: {x.category_hint}" if x.category_hint else ""),
                                     (f"⚑ jarimaga tortilgan: {x.precedent}" if x.precedent else "")) if t))]
            for n, x in enumerate(d.suggestions, 1)], {0, 3, 4}))
    else:
        body.append("<p>Taklif yo'q (voronka bo'sh: <code>python -m yadro funnel rebuild</code>, keyin "
                    "<code>funnel probe</code>).</p>")

    c = d.costs
    body.append("<h2>Xarajat <span class=muted>(ro'yxat narxida)</span></h2>")
    body.append(f"<p>API chaqiruvlar: {c.calls} (keshdan {c.cache_hits}), jami {h(_usd(c.cost_usd))}.</p>")
    if c.by_model:
        body.append(_h_table(["Model", "Chaqiruv", "Keshdan", "Xato", "$"], [
            [h(m.model), str(m.calls), str(m.cache_hits), str(m.errors), h(_usd(m.cost_usd))] for m in c.by_model],
            {1, 2, 3, 4}))
    body.append(f"<p>Ishga tushirishlar (costs): {c.run_count}, jami {h(_usd(c.runs_cost_usd))}"
                + (f"; oxirgi {len(c.runs)} tasi:" if c.run_count > len(c.runs) else ".") + "</p>")
    if c.runs:
        body.append(_h_table(["#", "Trigger", "Boshlangan (UTC)", "Tahlil", "Chaqiruv", "$"], [
            [str(r.id), h(r.trigger), h(_ts(r.started_at)), str(r.items), str(r.api_calls), h(_usd(r.cost_usd))]
            for r in c.runs], {0, 3, 4, 5}))
    body.append(f"<h2>Navbat ({h(d.gate)})</h2><p>{h(_queue_text(d.queue))}</p>")
    body.append('<p class="note">core.db va door1.db dan faqat o\'qib tuzildi; hamma qiymat bazadan.</p>')
    return ("<!doctype html>\n<html lang=\"uz\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>Kundalik digest {h(_ts(d.until))} UTC</title>\n<style>{_CSS}</style>\n</head>\n<body>\n"
            + "\n".join(body) + "\n</body>\n</html>\n")


# --- Telegram -----------------------------------------------------------------------------------

def tg(text) -> str:
    """Text for the Bot API's HTML parse mode, where only <, > and & must be entities."""
    return html.escape(str(text), quote=False)


def _tg_link(label: str, url: str | None) -> str:
    target = safe_url(url)  # never holds '"': quote() encodes it
    return f'<a href="{tg(target)}">{tg(label)}</a>' if target else tg(label)


def render_telegram(d: Digest) -> str:
    """The Bot API's HTML subset (b, i, a, code), every value escaped; each line closes its own tags,
    so the message can be split at any line."""
    out = [f"<b>Kundalik digest</b> · {tg(_ts(d.until))} UTC",
           f"Davr: {tg(d.label)} ({tg(_ts(d.since))} — {tg(_ts(d.until))} UTC)",
           f"Tahlillar: {d.analysed} ({tg(_levels_text(d))}); ko'rib chiqish kerak: {d.needs_review}"]
    if d.out_of_scope:
        out.append(f"<i>out_of_scope manbalar hisobga olinmadi: {d.out_of_scope} ta tahlil</i>")
    out += ["", f"<b>Yangi high/medium holatlar: {d.high + d.medium}</b> (high {d.high}, medium {d.medium})"]
    if not d.categories:
        out.append("Oynada yangi high/medium holat yo'q.")
    for g in d.categories:
        title = f" — {tg(g.title)}" if g.title else ""
        out.append(f"<b>{tg(g.code)}</b>{title}: {g.count} (high {g.high}, medium {g.medium})")
        for c in g.examples:
            rule = f"<code>{tg(c.rule_id or '-')}</code>" + (f" {tg(c.rule_title)}" if c.rule_title else "")
            channel = f" @{tg(c.channel)}" if c.channel else ""
            notes = "".join(f" · {tg(n)}" for n in _case_notes(c))
            out.append(f"• {tg(c.risk_level)} {_tg_link(post_label(c.url, c.item_id), c.url)}{channel} {rule}{notes}")
        if g.count > len(g.examples):
            out.append(f"  … yana {g.count - len(g.examples)} ta")

    out += ["", "<b>Eng ko'p buzgan kanallar</b>"]
    out += [f"{n}. @{tg(c.username)} — {c.risky} (high {c.high}, medium {c.medium}) / {c.analysed} tahlil"
            for n, c in enumerate(d.channels, 1)] or ["-"]

    out += ["", f"<b>O'chirilgan postlar: {d.deleted_total}</b>"]
    for p in d.deleted:
        channel = f" @{tg(p.channel)}" if p.channel else ""
        notes = "".join(f" · {tg(n)}" for n in _deleted_notes(p))
        out.append(f"• {tg(_ts(p.deleted_at))} {_tg_link(post_label(p.url, p.item_id), p.url)}{channel}{notes}")
    if d.deleted_total > len(d.deleted):
        out.append(f"  … yana {d.deleted_total - len(d.deleted)} ta")
    if not d.deleted_total:
        out.append("-")

    out += ["", f"<b>Yangi taklif qilingan kanallar</b> — <i>{tg(SUGGEST_LABEL)}</i>"]
    if d.suggestions:
        out.append(tg(_suggest_intro(d)))
        for n, x in enumerate(d.suggestions, 1):
            notes = "".join(f" · {tg(t)}" for t in _suggestion_notes(x))
            out.append(f"{n}. @{tg(x.ref)} {tg(_short(x.title, 40))}{notes} · ← {tg(', '.join(x.sources))}")
        out.append("Qo'shish: <code>python -m yadro suggest-channels</code> (avtomatik qo'shilmaydi)")
    else:
        out.append("-")

    c = d.costs
    out += ["", f"<b>Xarajat</b> (ro'yxat narxida): {tg(_usd(c.cost_usd))}, {c.calls} chaqiruv "
                f"(keshdan {c.cache_hits}); ishga tushirishlar: {c.run_count}, {tg(_usd(c.runs_cost_usd))}"]
    out += [f"• {tg(m.model)}: {m.calls} chaqiruv, xato {m.errors}, {tg(_usd(m.cost_usd))}" for m in c.by_model]
    out += ["", f"<b>Navbat</b>: {tg(_queue_text(d.queue))}"]
    return "\n".join(out)


def _utf16_len(text: str) -> int:
    """Telegram counts message length in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _cut_line(line: str, limit: int) -> list[str]:
    """A line longer than the limit goes out without tags (a cut could split a tag pair), cut where
    no entity such as &amp; is split."""
    if _utf16_len(line) <= limit:
        return [line]
    rest = re.sub(r"<[^>]*>", "", line)
    pieces = []
    while rest:
        end, size = 0, 0
        while end < len(rest) and size + _utf16_len(rest[end]) <= limit:
            size += _utf16_len(rest[end])
            end += 1
        amp = rest.rfind("&", 0, end)
        if end < len(rest) and amp > 0 and ";" not in rest[amp:end]:
            end = amp
        pieces.append(rest[:end])
        rest = rest[end:]
    return pieces


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Chunks of at most `limit` UTF-16 units, cut at line boundaries; blank chunks are dropped."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.split("\n"):
        for piece in _cut_line(line, limit):
            add = _utf16_len(piece) + (1 if current else 0)
            if current and size + add > limit:
                chunks.append("\n".join(current))
                current, size, add = [], 0, _utf16_len(piece)
            current.append(piece)
            size += add
    if current:
        chunks.append("\n".join(current))
    return [c.strip("\n") for c in chunks if c.strip()]


def mask_secret(text: str, secret: str | None) -> str:
    if not secret:
        return text
    out = text.replace(secret, "***")
    encoded = quote(secret, safe="")
    if encoded != secret:
        out = out.replace(encoded, "***")
    _, _, tail = secret.partition(":")
    if len(tail) >= 8:
        out = out.replace(tail, "***")
    return out


class _SecretFilter(logging.Filter):
    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a broken record is the logging module's business, not ours
            return True
        masked = mask_secret(message, self.secret)
        if masked != message:
            record.msg, record.args = masked, None
        return True


@contextmanager
def _masked_http_logs(secret: str):
    """httpx logs every request URL at INFO, and a Bot API URL carries the token. (httpcore's
    loggers show only the method, host and port.)"""
    flt = _SecretFilter(secret)
    logger = logging.getLogger("httpx")
    logger.addFilter(flt)
    try:
        yield
    finally:
        logger.removeFilter(flt)


@dataclass
class SendResult:
    ok: bool
    messages: int  # chunks the digest was split into
    sent: int  # chunks Telegram accepted, in order
    error: str | None = None  # the token is already masked out


def _post(client: httpx.Client, url: str, payload: dict, sleep: Callable[[float], None]) -> str | None:
    """None when Telegram accepted the message, else the reason. One retry after a 429 that asks
    for a short wait."""
    for attempt in range(2):
        try:
            r = client.post(url, json=payload)
        except Exception as e:  # noqa: BLE001 - the message may hold the URL; the caller masks it
            return f"{type(e).__name__}: {e}"
        try:
            body = r.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if r.status_code == 200 and body.get("ok"):
            return None
        retry = (body.get("parameters") or {}).get("retry_after")
        if (r.status_code == 429 and attempt == 0 and isinstance(retry, (int, float))
                and 0 <= retry <= MAX_RETRY_AFTER_SEC):
            sleep(float(retry))
            continue
        return f"HTTP {r.status_code}: {body.get('description') or r.reason_phrase}"
    return "HTTP 429: Too Many Requests"


def send_telegram(text: str, token: str, chat_id: str, client: httpx.Client | None = None, *,
                  parse_mode: str | None = "HTML", timeout: float = 30.0, api_base: str = TELEGRAM_API,
                  sleep: Callable[[float], None] | None = None, pause_sec: float = CHUNK_PAUSE_SEC) -> SendResult:
    """Posts `text` (see render_telegram) to the chat through the Bot API's sendMessage, split into
    <= TELEGRAM_LIMIT chunks at line boundaries, link previews off. Stops at the first refused chunk
    so the chat never gets the digest out of order. The token is never logged or returned."""
    chunks = split_message(text)
    if not BOT_TOKEN.fullmatch(token or ""):
        return SendResult(False, len(chunks), 0, "DIGEST_BOT_TOKEN ko'rinishi noto'g'ri (<raqam>:<kalit> kutilgan)")
    if not str(chat_id or "").strip():
        return SendResult(False, len(chunks), 0, "DIGEST_CHAT_ID bo'sh")
    sleep = sleep or time.sleep
    own = client is None
    client = client or httpx.Client(timeout=timeout)
    url = f"{api_base.rstrip('/')}/bot{token}/sendMessage"
    sent = 0
    try:
        with _masked_http_logs(token):
            for n, chunk in enumerate(chunks):
                if n and pause_sec > 0:
                    sleep(pause_sec)
                payload = {"chat_id": str(chat_id).strip(), "text": chunk, "disable_web_page_preview": True}
                if parse_mode:
                    payload["parse_mode"] = parse_mode
                error = _post(client, url, payload, sleep)
                if error is not None:
                    return SendResult(False, len(chunks), sent, mask_secret(error, token))
                sent += 1
    finally:
        if own:
            client.close()
    return SendResult(True, len(chunks), sent)
