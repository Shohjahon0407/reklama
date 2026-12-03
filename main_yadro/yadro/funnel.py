"""Funnel: which Telegram names the watched channels push their readers to.

  funnel rebuild    edges from every watched source to other Telegram names (forward, @mention, t.me
                    link, button) and between watched sources that share an affiliate id, promo code or
                    phone; built from the door's entities (read-only), replaced in one transaction
  funnel probe      t.me/s/<name>, then t.me/<name> when there is no public preview: channel, group,
                    user, bot or not_found (<= probe_limit per run, probe_interval_sec apart, cached); the
                    preview's post texts give the scope and signal_posts (posts with a rule regex signal)
  suggest-channels  watched-for candidates: unwatched channels ranked by sum(edge count x source risk);
                    nothing is added automatically. Groups, users and bots form a separate contact map.

The core never imports door code: the t.me pages are read here with httpx + selectolax.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx
from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import delete, func, select
from sqlalchemy.orm import sessionmaker

from yadro.db.models import Analysis, FunnelEdge, FunnelNode
from yadro.precedents import Precedents, compact
from yadro.scope import assess

if TYPE_CHECKING:
    from yadro.knowledge import Knowledge

USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
EDGE_TYPES = ("forward_source", "tg_username", "button_url", "affiliate_id", "promo_code", "phone")
SHARED_KINDS = {"affiliate_id": "shared_affiliate", "promo_code": "shared_promo", "phone": "shared_phone"}
NODE_TYPES = ("channel", "group", "user", "bot", "unknown")
MAX_EVIDENCE = 3
USER_AGENT = "yadro-funnel-probe/0.1 (+public t.me pages only)"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


# --- graph -------------------------------------------------------------------------------------

@dataclass
class _Agg:
    count: int = 0
    first: datetime | None = None
    last: datetime | None = None
    evidence: list[str] = field(default_factory=list)
    items: set = field(default_factory=set)

    def add(self, item_id: str, url: str | None, seen: datetime | None, note: str | None = None) -> None:
        if item_id in self.items:
            return
        self.items.add(item_id)
        self.count += 1
        seen = _aware(seen)
        if seen:
            self.first = min(self.first, seen) if self.first else seen
            self.last = max(self.last, seen) if self.last else seen
        ev = f"{url or item_id}" + (f" ({note})" if note else "")
        if len(self.evidence) < MAX_EVIDENCE and ev not in self.evidence:
            self.evidence.append(ev)


def _button_usernames(rows: list[dict]) -> set[str]:
    out = set()
    for r in rows:
        if r["type"] != "button_url":
            continue
        parts = urlsplit(r["value"])
        host = (parts.hostname or "").lower().removeprefix("www.")
        seg = parts.path.strip("/").split("/")[0] if parts.path else ""
        if host in ("t.me", "telegram.me", "telegram.dog") and USERNAME.fullmatch(seg or ""):
            out.add(seg.lower())
    return out


def build_graph(sources: list[dict], rows: list[dict]) -> tuple[dict, dict]:
    """(edges {(src_id, dst_ref, kind): _Agg}, display names {ref: name}) from door entity rows."""
    by_id = {s["id"]: s for s in sources}
    tracked = {s["username"].lower(): s for s in sources}
    edges: dict[tuple[int, str, str], _Agg] = defaultdict(_Agg)
    names: dict[str, str] = {}
    per_item: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        per_item[r["item_id"]].append(r)

    shared: dict[tuple[str, str], dict[int, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for item_id, item_rows in per_item.items():
        src_id = item_rows[0]["source_id"]
        src = by_id.get(src_id)
        if src is None:
            continue
        own = src["username"].lower()
        buttons = _button_usernames(item_rows)
        forwarded = {r["value"].lower() for r in item_rows
                     if r["type"] == "forward_source" and USERNAME.fullmatch(r["value"])}
        for r in item_rows:
            etype, value = r["type"], r["value"]
            if etype == "forward_source":
                if not USERNAME.fullmatch(value) or value.lower() == own:
                    continue
                ref, kind = value.lower(), "forward"
                if r.get("raw"):
                    names[ref] = r["raw"]
            elif etype == "tg_username":
                ref = value.lstrip("@").lower()
                if ref == own or not USERNAME.fullmatch(ref):
                    continue
                if (r.get("context") or "").startswith("forwarded from") or ref in forwarded:
                    continue  # the forward edge already counts it
                raw = r.get("raw") or ""
                if ref in buttons:
                    kind = "button"
                elif raw.startswith("@"):
                    kind = "mention"
                else:
                    kind = "tg_link"
            elif etype in SHARED_KINDS:
                shared[(etype, value)][src_id].append(r)
                continue
            else:
                continue
            edges[(src_id, ref, kind)].add(item_id, r.get("url"), r.get("seen_at"))

    for (etype, value), by_src in shared.items():
        if len(by_src) < 2:
            continue
        for src_id, src_rows in by_src.items():
            for other_id in by_src:
                if other_id == src_id:
                    continue
                agg = edges[(src_id, by_id[other_id]["username"].lower(), SHARED_KINDS[etype])]
                for r in src_rows:
                    agg.add(r["item_id"], r.get("url"), r.get("seen_at"), note=f"{etype}={value}")
    for ref, s in tracked.items():
        if s.get("title"):
            names.setdefault(ref, s["title"])
    return edges, names


def rebuild(Session: sessionmaker, reader, kw: dict) -> dict:
    """Recreates funnel_edges and funnel_nodes from the door's current data; probe results are kept."""
    sources = reader.list_sources(**kw)
    rows = reader.entity_rows(EDGE_TYPES, **kw)
    edges, names = build_graph(sources, rows)
    tracked = {s["username"].lower(): s for s in sources}
    by_id = {s["id"]: s for s in sources}
    refs = {dst for (_, dst, _) in edges} | set(tracked)
    with Session.begin() as s:
        old = {n.ref: n for n in s.scalars(select(FunnelNode))}
        kept = {ref: {c: getattr(n, c) for c in ("node_type", "probe_status", "title", "counter", "counter_kind",
                                                  "description", "scope", "probed_at", "signal_posts")}
                for ref, n in old.items()}
        s.execute(delete(FunnelEdge))
        s.execute(delete(FunnelNode))
        for (src_id, dst, kind), agg in sorted(edges.items(), key=lambda x: (x[0][0], x[0][1], x[0][2])):
            s.add(FunnelEdge(src_source_id=src_id, src_username=by_id[src_id]["username"].lower(), dst_ref=dst,
                             kind=kind, count=agg.count, first_seen=agg.first, last_seen=agg.last,
                             evidence=agg.evidence))
        for ref in sorted(refs):
            prev = kept.get(ref, {})
            src = tracked.get(ref)
            node = FunnelNode(ref=ref, display_name=names.get(ref), tracked=src is not None, **prev)
            if not prev.get("probed_at"):
                if src is not None:
                    node.node_type, node.title = "channel", src.get("title")
                    node.counter, node.counter_kind = src.get("subscribers"), "subscribers"
                else:
                    node.node_type = "bot" if ref.endswith("bot") else "unknown"
            s.add(node)
    kinds = Counter(k for (_, _, k) in edges)
    return {"edges": len(edges), "nodes": len(refs), "tracked": len(tracked), "by_kind": dict(kinds)}


# --- probing ----------------------------------------------------------------------------------

_SUFFIX = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}


def parse_count(text: str | None) -> int | None:
    """'1.02K' -> 1020, '50 777' -> 50777, '18 984 members, 342 online' -> 18984."""
    m = re.search(r"(\d[\d\s .,]*)\s*([KMB])?", text or "")
    if not m:
        return None
    number, suffix = re.sub(r"[\s ]", "", m.group(1)), m.group(2)
    if suffix:
        return int(round(float(number.replace(",", ".")) * _SUFFIX[suffix]))
    return int(re.sub(r"[.,]", "", number))


def _text(tree, selector: str, sep: str = " ") -> str | None:
    """Text of the first match; with sep=" " (titles) whitespace and line breaks collapse to one space."""
    node = tree.css_first(selector)
    if node is None:
        return None
    out = node.text(separator=sep, strip=True)
    if sep == " ":
        out = re.sub(r"\s+", " ", out).strip()
    return out or None


def parse_preview(html: str) -> dict | None:
    """t.me/s/<name>: a channel with a public preview, or None when the page is not one."""
    tree = LexborHTMLParser(html)
    title = _text(tree, ".tgme_channel_info_header_title")
    if not title and not tree.css_first(".tgme_widget_message"):
        return None
    counter, kind = None, None
    for c in tree.css(".tgme_channel_info_counter"):
        ctype = _text(c, ".counter_type") or ""
        if ctype.startswith(("subscriber", "member")):
            counter, kind = parse_count(_text(c, ".counter_value")), ctype.rstrip("s") + "s"
            break
    posts = [n.text(separator="\n", strip=True) for n in tree.css(".tgme_widget_message_text")]
    return {"node_type": "channel", "probe_status": "ok", "title": title, "counter": counter,
            "counter_kind": kind, "description": _text(tree, ".tgme_channel_info_description", "\n"),
            "posts": [p for p in posts if p]}


def parse_landing(html: str, ref: str) -> dict:
    """t.me/<name>: what kind of Telegram object the name is."""
    tree = LexborHTMLParser(html)
    title = _text(tree, ".tgme_page_title")
    extra = _text(tree, ".tgme_page_extra") or ""
    description = _text(tree, ".tgme_page_description", "\n")
    buttons = " ".join(n.text(strip=True) for n in tree.css(".tgme_page_action a, a.tgme_action_button_new"))
    out = {"title": title, "description": description, "counter": None, "counter_kind": None}
    if not title:
        return {**out, "node_type": "unknown", "probe_status": "not_found", "description": None}
    if "Start Bot" in buttons or (ref.lower().endswith("bot") and "subscribers" not in extra):
        return {**out, "node_type": "bot", "probe_status": "ok"}
    if re.search(r"\bmembers?\b", extra):
        return {**out, "node_type": "group", "probe_status": "ok", "counter": parse_count(extra),
                "counter_kind": "members"}
    if re.search(r"\bsubscribers?\b", extra):
        # a channel whose t.me/s/ preview is switched off
        return {**out, "node_type": "channel", "probe_status": "preview_disabled", "counter": parse_count(extra),
                "counter_kind": "subscribers"}
    if "Send Message" in buttons or extra.startswith("@"):
        return {**out, "node_type": "user", "probe_status": "ok"}
    return {**out, "node_type": "unknown", "probe_status": "ok"}


class Prober:
    def __init__(self, settings, client: httpx.AsyncClient | None = None, sleep=asyncio.sleep):
        self.cfg = settings.funnel
        self.client = client or httpx.AsyncClient(
            timeout=self.cfg.timeout_sec, follow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
        self._sleep = sleep
        self._requests = 0

    async def _get(self, url: str) -> httpx.Response:
        if self._requests:
            await self._sleep(self.cfg.probe_interval_sec)
        self._requests += 1
        return await self.client.get(url)

    async def probe(self, ref: str) -> dict:
        try:
            r = await self._get(f"https://t.me/s/{ref}")
            if r.status_code == 200:
                found = parse_preview(r.text)
                if found:
                    return found
            r = await self._get(f"https://t.me/{ref}")
            if r.status_code == 404:
                return {"node_type": "unknown", "probe_status": "not_found"}
            if r.status_code != 200:
                return {"probe_status": "error", "error": f"HTTP {r.status_code}"}
            return parse_landing(r.text, ref)
        except httpx.HTTPError as e:
            return {"probe_status": "error", "error": f"{type(e).__name__}: {e}"}

    async def aclose(self) -> None:
        await self.client.aclose()


def signal_post_count(texts: list[str], knowledge: Knowledge) -> int:
    """Posts with a rule regex signal (signal or strong signal; feature flags such as "no state language"
    do not count: every Russian post would)."""
    from yadro.sampling import text_hits

    return sum(1 for t in texts if text_hits(t, knowledge).signal_rules)


def save_probe(Session: sessionmaker, ref: str, result: dict, now: datetime | None = None,
               knowledge: Knowledge | None = None) -> FunnelNode:
    """knowledge: needed for signal_posts when the result carries preview posts."""
    now = now or utcnow()
    with Session.begin() as s:
        node = s.get(FunnelNode, ref) or FunnelNode(ref=ref, node_type="unknown", tracked=False)
        s.add(node)
        node.probe_status = result.get("probe_status")
        if result.get("probe_status") != "error":
            for key in ("node_type", "title", "counter", "counter_kind", "description"):
                if key in result:
                    setattr(node, key, result[key])
            posts = result.get("posts")
            if posts is not None:
                node.scope = assess(posts, title=node.title, description=node.description).scope
                if knowledge is not None:
                    node.signal_posts = signal_post_count(posts, knowledge)
            else:
                node.signal_posts = None  # no public preview: the posts could not be read
                if node.title or node.description:
                    node.scope = assess([], title=node.title, description=node.description).scope
        node.probed_at = now
        s.flush()
        s.expunge(node)
        return node


def probe_queue(Session: sessionmaker, limit: int, cache_days: int, force: bool = False,
                risks: dict[int, float] | None = None, now: datetime | None = None) -> list[str]:
    """Untracked nodes worth probing first: highest sum(edge count x source risk), then most edges."""
    now = now or utcnow()
    with Session() as s:
        nodes = {n.ref: n for n in s.scalars(select(FunnelNode).where(FunnelNode.tracked.is_(False)))}
        edges = s.scalars(select(FunnelEdge).where(FunnelEdge.dst_ref.in_(list(nodes)))).all()
    weight: dict[str, float] = defaultdict(float)
    counts: dict[str, int] = defaultdict(int)
    for e in edges:
        weight[e.dst_ref] += e.count * (risks or {}).get(e.src_source_id, 0.0)
        counts[e.dst_ref] += e.count
    fresh = now - timedelta(days=cache_days)
    todo = [ref for ref, n in nodes.items()
            if force or n.probed_at is None or _aware(n.probed_at) < fresh]
    todo.sort(key=lambda r: (-weight[r], -counts[r], r))
    return todo[:limit]


async def probe_many(Session: sessionmaker, prober: Prober, refs: list[str],
                     knowledge: Knowledge | None = None) -> list[tuple[str, dict]]:
    out = []
    for ref in refs:
        result = await prober.probe(ref)
        save_probe(Session, ref, result, knowledge=knowledge)
        out.append((ref, result))
    return out


# --- ranking ----------------------------------------------------------------------------------

RISKY_LEVELS = ("high", "medium")


def source_risks(Session: sessionmaker, sources: list[dict], item_sources, window_days: int,
                 estimate=None, gate: str = "telegram", now: datetime | None = None) -> dict[int, tuple[float, bool]]:
    """source id -> (share of high+medium among the current analyses of its posts in the window, estimated).

    item_sources(ids) maps item ids to door source ids. A source without analyses in the window gets
    estimate(source_id) instead (share of posts with strong triage signals), flagged as estimated."""
    now = now or utcnow()
    since = now - timedelta(days=window_days)
    with Session() as s:
        latest = (select(func.max(Analysis.id).label("id"))
                  .where(Analysis.status == "done", Analysis.trigger.notin_(["eval", "dry"]), Analysis.gate == gate)
                  .group_by(Analysis.item_id).subquery())
        rows = s.execute(select(Analysis.item_id, Analysis.risk_level)
                         .join(latest, latest.c.id == Analysis.id)
                         .where(Analysis.finished_at >= since)).all()
    mapping = item_sources([r[0] for r in rows]) if rows else {}
    stats: dict[int, list[int]] = {}
    for item_id, level in rows:
        src_id = mapping.get(item_id)
        if src_id is None:
            continue
        st = stats.setdefault(src_id, [0, 0])
        st[0] += 1
        st[1] += level in RISKY_LEVELS
    out: dict[int, tuple[float, bool]] = {}
    for src in sources:
        total, risky = stats.get(src["id"], (0, 0))
        if total:
            out[src["id"]] = (risky / total, False)
        else:
            out[src["id"]] = (estimate(src["id"]) if estimate else 0.0, True)
    return out


def triage_estimator(knowledge: Callable[[], Knowledge], reader, kw: dict,
                     posts: int = 100) -> Callable[[int], float]:
    """estimate(source_id) for source_risks: the share of the source's latest posts with a strong triage
    signal. A bare "Reklama" marker only says the post is an ad, not that it breaks a rule, so it does
    not count. `knowledge` is called only when an estimate is needed (a source without analyses)."""
    from yadro.triage import triage

    def estimate(source_id: int) -> float:
        items = reader.load_items(reader.source_item_ids(source_id, limit=posts, **kw), **kw)
        if not items:
            return 0.0
        know = knowledge()
        strong = 0
        for it in items:
            t = triage(it, know, control_pct=0)
            strong += t.score >= 100 and any(not r.startswith("ad_marker:") for r in t.reasons)
        return strong / len(items)
    return estimate


def ranking_sources(Session: sessionmaker) -> set[int]:
    """Sources with at least one funnel edge that counts in the ranking (not shared_*)."""
    with Session() as s:
        return set(s.scalars(select(FunnelEdge.src_source_id)
                             .where(FunnelEdge.kind.notin_(list(SHARED_KINDS.values()))).distinct()))


def ranking_risks(Session: sessionmaker, reader, kw: dict, window_days: int, knowledge: Callable[[], Knowledge],
                  src_ids: set[int]) -> dict[int, tuple[float, bool]]:
    """source_risks of the watched sources in src_ids, with the triage estimate for those without
    analyses in the window: the risks `suggest-channels`, `funnel probe` and the digest rank by."""
    sources = [s for s in reader.list_sources(**kw) if s["id"] in src_ids]
    return source_risks(Session, sources, lambda ids: reader.item_sources(ids, **kw), window_days,
                        triage_estimator(knowledge, reader, kw))


@dataclass
class Suggestion:
    ref: str
    title: str | None
    node_type: str
    probe_status: str | None
    counter: int | None
    counter_kind: str | None
    scope: str | None
    score: float
    edges: int
    sources: list[str]
    kinds: list[str]
    estimated: bool
    category_hint: str | None
    precedent: dict | None = None
    tracked: bool = False
    signal_posts: int | None = None


def suggestion_problem(x: Suggestion) -> str | None:
    """Why a probed channel is not shown as a candidate (None: it is). A candidate must be a channel, aimed at
    Uzbekistan and have at least one preview post with a prefilter rule signal."""
    if x.node_type != "channel":
        return f"turi {x.node_type}"
    if x.scope != "uz":
        return f"scope {x.scope or 'aniqlanmagan'} (uz emas)"
    if x.signal_posts is None:
        return "postlari o'qilmagan (preview yo'q yoki eski probe: funnel probe --force)"
    if x.signal_posts < 1:
        return "preview postlarida prefilter signali yo'q"
    return None


def rank(Session: sessionmaker, sources: list[dict], risks: dict[int, tuple[float, bool]],
         precedents: Precedents | None = None, include_tracked: bool = False) -> list[Suggestion]:
    """Nodes ranked by sum(edge count x source risk). Shared-value edges (affiliate, promo, phone) only
    link watched sources to each other and are left out of the ranking."""
    by_id = {s["id"]: s for s in sources}
    with Session() as s:
        q = select(FunnelNode)
        if not include_tracked:
            q = q.where(FunnelNode.tracked.is_(False))
        nodes = {n.ref: n for n in s.scalars(q)}
        edges = s.scalars(select(FunnelEdge).where(FunnelEdge.dst_ref.in_(list(nodes)),
                                                  FunnelEdge.kind.notin_(list(SHARED_KINDS.values())))).all()
    grouped: dict[str, list[FunnelEdge]] = defaultdict(list)
    for e in edges:
        grouped[e.dst_ref].append(e)
    pages = {p.key: p for p in (precedents.active if precedents else []) if p.kind == "page"}
    out = []
    for ref, es in grouped.items():
        n = nodes[ref]
        score, estimated = 0.0, False
        cats: Counter = Counter()
        for e in es:
            risk, est = risks.get(e.src_source_id, (0.0, True))
            score += e.count * risk
            estimated |= est
            cat = (by_id.get(e.src_source_id) or {}).get("category")
            if cat:
                cats[cat] += e.count
        p = pages.get(compact(ref)) or (pages.get(compact(n.title)) if n.title else None)
        out.append(Suggestion(
            ref=ref, title=n.title or n.display_name, node_type=n.node_type, probe_status=n.probe_status,
            counter=n.counter, counter_kind=n.counter_kind, scope=n.scope, score=round(score, 3),
            edges=sum(e.count for e in es), sources=sorted({e.src_username for e in es}),
            kinds=sorted({e.kind for e in es}), estimated=estimated,
            category_hint=cats.most_common(1)[0][0] if cats else None,
            precedent=p.to_hit("funnel_node", ref, "exact") if p else None, tracked=bool(n.tracked),
            signal_posts=n.signal_posts,
        ))
    out.sort(key=lambda x: (-x.score, -x.edges, x.ref))
    return out
