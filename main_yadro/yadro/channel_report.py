"""`channel-report`: which channels are worth analysing, from local data only (no model call, free).

Per channel: posts in door1.db, posts of the last 14 days, share of posts with an ad marker
(prefilter.policy_ad_marker), share with a prefilter signal per category (sampling), pending items and the
estimated cost to analyse them (policy.CostEstimator), a recommended tier with its reason, and proposals
drawn from the current analyses. Nothing is changed: tiers are set at the door by a person.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from yadro import policy as pol
from yadro.db.models import Analysis
from yadro.prefilter import policy_ad_marker
from yadro.sampling import prefilter_hits

RECENT_DAYS = 14
POSTS = 500  # latest posts per channel the shares are computed over
RISKY_SOURCE_CATEGORIES = {"gambling", "fraud_invest", "health"}  # door category hints
RISKY_CATEGORIES = ("GAMBLING", "FRAUD_INVEST")
BAD_RULES = {"PROHIBITED_GOODS_04", "PROHIBITED_GOODS_05"}  # biologically active supplements (BAD)
NOISY_CATEGORIES = {"LANGUAGE_CURRENCY"}  # any Russian post or "$" in news fires it: not a channel signal
AD_SHARE_CONTROL = 0.10
SIGNAL_SHARE_CONTROL = 0.15
STRONG_MIN_SHARE = 0.05
STRONG_MIN_POSTS = 3
QUIET_RUN = 50  # newest current analyses of a high channel without medium/high -> propose control/off


@dataclass
class Channel:
    source: dict
    recent: int = 0
    pending: int = 0
    considered: int = 0
    ad_posts: int = 0
    signal_posts: int = 0  # any category except the noisy ones
    by_category: dict[str, int] = field(default_factory=dict)
    risky_signal_posts: int = 0  # gambling / fraud / BAD regex signal
    risky_strong_posts: int = 0
    risky_kinds: set = field(default_factory=set)
    cost: float = 0.0
    risk_levels: list[str] = field(default_factory=list)  # current analyses, newest post first
    recommended: str = "off"
    reason: str = ""
    warning: str | None = None

    @property
    def username(self) -> str:
        return self.source["username"]

    @property
    def tier(self) -> str:
        return self.source["tier"]

    def share(self, n: int) -> float:
        return n / self.considered if self.considered else 0.0

    @property
    def strong_risky(self) -> bool:
        return self.risky_strong_posts > 0 or (
            self.risky_signal_posts >= STRONG_MIN_POSTS and self.share(self.risky_signal_posts) >= STRONG_MIN_SHARE)


@dataclass
class Report:
    generated_at: datetime
    has_tier_column: bool
    channels: list[Channel]
    plan: pol.PolicyPlan
    method: list[str]
    proposals: list[str]
    categories: list[str]
    markdown: str = ""


def current_risks(Session, gate: str = "telegram") -> dict[str, str]:
    """item_id -> risk level of its current analysis (latest done, not eval/dry)."""
    with Session() as s:
        latest = (select(func.max(Analysis.id).label("id"))
                  .where(Analysis.status == "done", Analysis.trigger.notin_(["eval", "dry"]), Analysis.gate == gate)
                  .group_by(Analysis.item_id).subquery())
        return {i: (r or "none") for i, r in s.execute(select(Analysis.item_id, Analysis.risk_level)
                                                       .join(latest, latest.c.id == Analysis.id))}


def recommend(ch: Channel) -> None:
    hm = sum(1 for r in ch.risk_levels if r in ("high", "medium"))
    category = (ch.source.get("category") or "").lower()
    ad, sig = ch.share(ch.ad_posts), ch.share(ch.signal_posts)
    if hm:
        ch.recommended, ch.reason = "high", f"joriy tahlillarda {hm} ta high/medium"
    elif category in RISKY_SOURCE_CATEGORIES:
        ch.recommended, ch.reason = "high", f"kanal toifasi `{category}`"
    elif ad >= AD_SHARE_CONTROL:
        ch.recommended = "control"
        ch.reason = (f"reklama belgili postlar {ad:.0%} (>= {AD_SHARE_CONTROL:.0%}): belgilisi off'da ham tahlil "
                     "qilinadi, namuna belgisiz reklamani ushlaydi")
    elif sig >= SIGNAL_SHARE_CONTROL:
        ch.recommended, ch.reason = "control", f"prefilter signalli postlar {sig:.0%} (>= {SIGNAL_SHARE_CONTROL:.0%})"
    else:
        ch.recommended = "off"
        ch.reason = (f"reklama belgisi {ad:.0%}, signal {sig:.0%}: asosan yangilik/toza kontent; "
                     "reklama belgili postlar baribir tahlil qilinadi")
    if ch.strong_risky and "off" in (ch.recommended, ch.tier):
        kinds = ", ".join(sorted(ch.risky_kinds)) or "-"
        ch.warning = (f"o'chirmang — foydalanuvchi qarori kerak: kuchli signallar ({kinds}; kuchli {ch.risky_strong_posts}, "
                      f"signal {ch.risky_signal_posts} post)")


def build(app, queue, posts: int = POSTS, now: datetime | None = None) -> Report:
    now = now or datetime.now(timezone.utc)
    reader, kw = queue.reader, queue.kw
    knowledge = app.knowledge
    sources = reader.list_sources(**kw)
    activity = reader.source_activity(now - timedelta(days=RECENT_DAYS), **kw)
    risks = current_risks(app.Session, queue.gate)
    estimator = pol.CostEstimator(app.Session, app.settings, knowledge)
    plan = pol.plan(queue, queue.policy, estimator)
    rule_cat = {r.id: r.category for r in knowledge.active_rules()}
    categories = sorted(knowledge.categories)

    channels = []
    for src in sources:
        ch = Channel(src)
        act = activity.get(src["id"], {})
        ch.recent, ch.pending = act.get("recent", 0), act.get("pending", 0)
        ids = reader.source_item_ids(src["id"], limit=1_000_000, **kw)
        ch.risk_levels = [risks[i] for i in ids if i in risks]
        latest = ids[:posts]
        for n in range(0, len(latest), pol.LOAD_BATCH):
            for item in reader.load_items(latest[n:n + pol.LOAD_BATCH], **kw):
                ch.considered += 1
                ch.ad_posts += policy_ad_marker(item.text or "") is not None
                h = prefilter_hits(item, knowledge)
                for c in h.categories:
                    ch.by_category[c] = ch.by_category.get(c, 0) + 1
                ch.signal_posts += bool(h.categories - NOISY_CATEGORIES)
                risky = {r for r in h.signal_rules if rule_cat.get(r) in RISKY_CATEGORIES or r in BAD_RULES}
                strong = risky & h.strong_rules
                ch.risky_signal_posts += bool(risky)
                ch.risky_strong_posts += bool(strong)
                ch.risky_kinds |= {("BAD" if r in BAD_RULES else rule_cat.get(r)) for r in risky}
        st = plan.sources.get(src["username"].lower())
        ch.cost = st.cost_before if st else 0.0
        recommend(ch)
        channels.append(ch)

    proposals = []
    for ch in channels:
        recent = ch.risk_levels[:QUIET_RUN]
        if ch.tier == "high" and len(recent) >= QUIET_RUN and not any(r in ("high", "medium") for r in recent):
            proposals.append(f"@{ch.username}: oxirgi {QUIET_RUN} ta tahlil qilingan postda medium/high yo'q -> "
                             "control yoki off ga o'tkazish")
        if ch.tier == "control":
            highs = sum(1 for r in ch.risk_levels if r == "high")
            if highs:
                proposals.append(f"@{ch.username}: control kanalda {highs} ta high tahlil -> high ga ko'tarish")
    rep = Report(now, plan.has_tier_column, channels, plan, estimator.method(), proposals, categories)
    rep.markdown = render(rep, posts)
    return rep


def _pct(x: float) -> str:
    return f"{x:.0%}"


def _cell(text) -> str:
    return " ".join(str(text if text is not None else "-").split()).replace("|", "\\|")


def render(rep: Report, posts: int) -> str:
    L = [f"# Kanallar hisoboti — {rep.generated_at:%Y-%m-%d %H:%M} UTC", "",
         "Modelsiz (bepul), faqat o'qish. Daraja (tier) eshikda belgilanadi (`channels.yaml` `tier:` / "
         "`sources.tier`); bu hisobot hech narsani o'zgartirmaydi.", ""]
    if not rep.has_tier_column:
        L += ["> door1.db da `sources.tier` ustuni hali yo'q (eski eshik bazasi): barcha kanallar `high` "
              "hisoblanadi, navbat siyosati hech narsani o'tkazmaydi.", ""]
    L += ["## 1. Kanallar", "",
          f"Ulushlar har kanalning oxirgi {posts} ta posti bo'yicha. «Signal» — LANGUAGE_CURRENCY dan boshqa "
          "toifalardagi prefilter signali. Narx — kanalning barcha pending postlarini to'liq tahlil qilish taxmini.", "",
          "| # | username | nomi | obunachi | daraja | postlar | 14 kun | reklama belgisi | signal | pending "
          "| taxminiy narx | tavsiya |",
          "|---:|---|---|---:|---|---:|---:|---:|---:|---:|---:|---|"]
    for n, ch in enumerate(sorted(rep.channels, key=lambda c: (-c.pending, c.username)), 1):
        s = ch.source
        L.append(f"| {n} | @{_cell(ch.username)} | {_cell(s.get('title'))[:40]} | {s.get('subscribers') or '-'} "
                 f"| {ch.tier} | {s.get('items', 0)} | {ch.recent} | {_pct(ch.share(ch.ad_posts))} "
                 f"| {_pct(ch.share(ch.signal_posts))} | {ch.pending} | ${ch.cost:.4f} "
                 f"| {ch.recommended}{' ⚠' if ch.warning else ''} |")
    total = sum(c.cost for c in rep.channels)
    L += ["", f"Jami pending: {sum(c.pending for c in rep.channels)}, taxminiy narx ${total:.4f}.", ""]

    L += ["## 2. Prefilter signallari toifa bo'yicha", "",
          "Postlar ulushi (`sampling.categories_hit`: qoida regex signali, kuchli signal yoki xususiyat). "
          "«Kuchli xavf» — qimor / FRAUD_INVEST / BAD (PROHIBITED_GOODS_04-05) signalli postlar (kuchli/hammasi).", "",
          "| username | " + " | ".join(rep.categories) + " | kuchli xavf |",
          "|---|" + "---:|" * len(rep.categories) + "---|"]
    for ch in sorted(rep.channels, key=lambda c: c.username):
        cells = " | ".join(_pct(ch.share(ch.by_category.get(c, 0))) for c in rep.categories)
        L.append(f"| @{_cell(ch.username)} | {cells} | {ch.risky_strong_posts}/{ch.risky_signal_posts} |")

    L += ["", "## 3. Tavsiya etilgan daraja", "",
          "| username | hozir | tavsiya | sabab | ogohlantirish |", "|---|---|---|---|---|"]
    order = {"high": 0, "control": 1, "off": 2}
    for ch in sorted(rep.channels, key=lambda c: (order[c.recommended], c.username)):
        L.append(f"| @{_cell(ch.username)} | {ch.tier} | **{ch.recommended}** | {_cell(ch.reason)} "
                 f"| {_cell(ch.warning) if ch.warning else ''} |")
    L += ["", f"Qoidalar: joriy tahlillarda high/medium bo'lsa yoki kanal toifasi "
              f"{'/'.join(sorted(RISKY_SOURCE_CATEGORIES))} -> high; reklama belgisi >= {AD_SHARE_CONTROL:.0%} "
              f"yoki signal >= {SIGNAL_SHARE_CONTROL:.0%} -> control; qolgani off. Off nomzodda (yoki hozir off kanalda) "
              f"kuchli qimor/firibgarlik/BAD signali bo'lsa (kuchli signalli post >= 1 yoki signalli post >= "
              f"{STRONG_MIN_POSTS} va >= {STRONG_MIN_SHARE:.0%}) — «o'chirmang — foydalanuvchi qarori kerak».", ""]

    L += ["## 4. Navbat siyosati ta'siri (dry-run)", "", "```", *pol.format_plan(rep.plan, dry_run=True), "```", ""]

    L += ["## 5. Takliflar", "", "Faqat taklif: hech narsa avtomatik o'zgarmaydi.", ""]
    L += [f"- {p}" for p in rep.proposals] or ["- Hozircha taklif yo'q."]
    L += ["", f"(high kanal: oxirgi {QUIET_RUN} ta joriy tahlilda medium/high yo'q -> control/off; control kanal: "
              "birorta high -> high.)", ""]

    L += ["## 6. Usul: narx taxmini", "", *rep.method, ""]
    return "\n".join(L)
