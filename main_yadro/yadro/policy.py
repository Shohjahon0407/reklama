"""Channel tier policy: which pending posts are analysed at all (no model call, nothing deleted).

  high     every post (unchanged behaviour)
  control  a deterministic sample (sha256(item_id) % 100 < policy.control_sample_pct) plus posts with a strong
           triage signal (triage score >= 100)
  off      only posts with an ad marker (prefilter.policy_ad_marker: "Reklama", "(реклама)", "#reklama", "Homiy")

Excluded posts get analysis_status `skipped_by_policy` (compare-and-set from pending). Every decision is
reversible: `reprocess --channel <u>` puts them back and records queue_state.policy_override, which this
policy always respects. The tier comes from the door (sources.tier); see readers/door1.SOURCE_TIERS.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from main_yadro.core_contract import CoreInput
from yadro.config import Settings
from yadro.db.models import Analysis, QueueState
from yadro.knowledge import Knowledge
from yadro.prefilter import policy_ad_marker
from yadro.triage import is_control, triage

SKIPPED = "skipped_by_policy"
STRONG_SCORE = 100
LOAD_BATCH = 400


@dataclass(frozen=True)
class Decision:
    keep: bool
    reason: str


class Policy:
    def __init__(self, settings: Settings, knowledge: Callable[[], Knowledge]):
        self.pct = settings.policy.control_sample_pct
        self._knowledge = knowledge

    def quick(self, item_id: str, tier: str, override: bool = False) -> Decision | None:
        """The decision when it needs no item content, else None (see decide)."""
        if tier == "high":
            return Decision(True, "high kanal")
        if override:
            return Decision(True, "qo'lda qaytarilgan (reprocess --channel)")
        if tier == "control" and self.pct > 0 and is_control(item_id, self.pct):
            return Decision(True, f"control namunasi {self.pct}%")
        return None

    def decide(self, item: CoreInput, tier: str, override: bool = False) -> Decision:
        quick = self.quick(item.item_id, tier, override)
        if quick is not None:
            return quick
        marker = policy_ad_marker(item.text or "")
        if marker:
            return Decision(True, f"reklama belgisi ({marker})")
        if tier == "control":
            if triage(item, self._knowledge(), control_pct=0).score >= STRONG_SCORE:
                return Decision(True, "kuchli triage signali")
            return Decision(False, "control: namunada emas, kuchli signal yo'q")
        return Decision(False, f"{tier}: reklama belgisi yo'q")


def overrides(Session: sessionmaker, gate: str, ids: list[str]) -> set[str]:
    out: set[str] = set()
    with Session() as s:
        for n in range(0, len(ids), 500):
            out.update(s.scalars(select(QueueState.item_id).where(
                QueueState.gate == gate, QueueState.item_id.in_(ids[n:n + 500]),
                QueueState.policy_override.is_(True))))
    return out


# --- cost estimate -----------------------------------------------------------------------------

class CostEstimator:
    """USD to analyse a post: the measured average of done analyses (queue/manual) with the triage tier this
    post would get now; the overall measured average when that tier has no measurement yet."""

    def __init__(self, Session: sessionmaker, settings: Settings, knowledge: Knowledge):
        self.settings = settings
        self.knowledge = knowledge
        with Session() as s:
            rows = s.execute(select(Analysis.triage_tier, Analysis.triage_control, func.count(),
                                    func.coalesce(func.sum(Analysis.cost_usd), 0.0))
                             .where(Analysis.status == "done", Analysis.trigger.in_(["queue", "manual"]))
                             .group_by(Analysis.triage_tier, Analysis.triage_control)).all()
        acc: dict[str, list[float]] = {}
        for tier, control, n, cost in rows:
            # A control skip runs the full pipeline; analyses from before triage were full as well.
            key = "full" if control or not tier else tier
            a = acc.setdefault(key, [0, 0.0])
            a[0] += n
            a[1] += float(cost)
        self.by_tier = {k: (int(n), c / n) for k, (n, c) in acc.items() if n}
        total_n = sum(n for n, _ in acc.values())
        self.overall = (sum(c for _, c in acc.values()) / total_n) if total_n else 0.0
        self.measured = total_n

    def tier_of(self, item: CoreInput) -> str:
        if not self.settings.triage.enabled:
            return "full"
        t = triage(item, self.knowledge, control_pct=self.settings.triage.control_pct)
        return "full" if t.runs_full else t.tier

    def estimate(self, item: CoreInput) -> float:
        tier = self.tier_of(item)
        return self.by_tier[tier][1] if tier in self.by_tier else self.overall

    def method(self) -> list[str]:
        if not self.measured:
            return ["core.db da hali tugallangan tahlil yo'q: narx $0 deb olindi (o'lchov yo'q)."]
        lines = [f"Har post uchun: hozirgi triage darajasi (skip / cheap / full; nazorat namunasi full) bo'yicha "
                 f"core.db dagi tugallangan tahlillarning (`analyses.cost_usd`, ya'ni `api_calls` yig'indisi; "
                 f"trigger queue/manual) o'rtacha narxi; o'lchov yo'q darajada umumiy o'rtacha "
                 f"${self.overall:.5f} ({self.measured} ta tahlil)."]
        for tier in ("skip", "cheap", "full"):
            if tier in self.by_tier:
                n, avg = self.by_tier[tier]
                lines.append(f"- {tier}: {n} ta tahlil, o'rtacha ${avg:.5f}")
            else:
                lines.append(f"- {tier}: o'lchov yo'q -> umumiy o'rtacha")
        return lines


# --- planning and applying ---------------------------------------------------------------------

@dataclass
class TierStats:
    pending: int = 0
    keep: int = 0
    skip: int = 0
    cost_before: float = 0.0
    cost_after: float = 0.0


@dataclass
class PolicyPlan:
    has_tier_column: bool
    control_pct: int
    tiers: dict[str, TierStats] = field(default_factory=dict)
    sources: dict[str, TierStats] = field(default_factory=dict)  # username -> its pending items
    skip_ids: list[str] = field(default_factory=list)
    reasons: dict[str, int] = field(default_factory=dict)  # why kept / skipped -> count
    applied: int | None = None  # rows actually changed by apply()

    @property
    def before(self) -> int:
        return sum(t.pending for t in self.tiers.values())

    @property
    def after(self) -> int:
        return sum(t.keep for t in self.tiers.values())

    @property
    def cost_before(self) -> float:
        return sum(t.cost_before for t in self.tiers.values())

    @property
    def cost_after(self) -> float:
        return sum(t.cost_after for t in self.tiers.values())


def all_pending_refs(queue) -> list:
    out, after = [], None
    while True:
        refs = queue.reader.list_pending(limit=1000, after=after, **queue.kw)
        if not refs:
            return out
        out.extend(refs)
        after = (refs[-1].fetched_at, refs[-1].item_id)


def plan(queue, policy: Policy, estimator: CostEstimator) -> PolicyPlan:
    """What the policy would do with every pending item now (reads only)."""
    refs = all_pending_refs(queue)
    over = overrides(queue.Session, queue.gate, [r.item_id for r in refs])
    out = PolicyPlan(queue.reader.has_source_tier(**queue.kw), policy.pct)
    for n in range(0, len(refs), LOAD_BATCH):
        chunk = refs[n:n + LOAD_BATCH]
        items = {i.item_id: i for i in queue.reader.load_items([r.item_id for r in chunk], **queue.kw)}
        for ref in chunk:
            item = items.get(ref.item_id)
            if item is None:
                continue
            d = policy.decide(item, ref.source_tier, ref.item_id in over)
            cost = estimator.estimate(item)
            for st in (out.tiers.setdefault(ref.source_tier, TierStats()),
                       out.sources.setdefault((ref.source_username or "-").lower(), TierStats())):
                st.pending += 1
                st.cost_before += cost
                if d.keep:
                    st.keep += 1
                    st.cost_after += cost
                else:
                    st.skip += 1
            key = ("qoldi: " if d.keep else "o'tkaziladi: ") + d.reason
            out.reasons[key] = out.reasons.get(key, 0) + 1
            if not d.keep:
                out.skip_ids.append(ref.item_id)
    return out


def apply(queue, p: PolicyPlan) -> int:
    """pending -> skipped_by_policy for the planned ids (compare-and-set); an override recorded since the
    plan was made wins."""
    over = overrides(queue.Session, queue.gate, p.skip_ids)
    changed = sum(queue.reader.mark_status(i, SKIPPED, expect="pending", **queue.kw)
                  for i in p.skip_ids if i not in over)
    p.applied = changed
    return changed


def format_plan(p: PolicyPlan, dry_run: bool) -> list[str]:
    head = "Navbat siyosati (dry-run: hech narsa o'zgarmadi)" if dry_run else "Navbat siyosati qo'llandi"
    lines = [head + ":"]
    if not p.has_tier_column:
        lines.append("  door1.db da sources.tier ustuni yo'q (eski eshik bazasi): barcha kanallar `high`, "
                     "navbat o'zgarmaydi.")
    lines.append(f"  navbat (pending): {p.before} -> {p.after} ({p.before - p.after} ta skipped_by_policy"
                 + (f", amalda o'zgartirildi {p.applied}" if p.applied is not None else "") + ")")
    lines.append(f"  taxminiy narx: ${p.cost_before:.4f} -> ${p.cost_after:.4f}")
    lines.append(f"  {'daraja':8} {'pending':>8} {'qoladi':>8} {'skip':>8} {'narx oldin':>11} {'narx keyin':>11}")
    for tier in ("high", "control", "off"):
        t = p.tiers.get(tier)
        if t is None:
            continue
        lines.append(f"  {tier:8} {t.pending:>8} {t.keep:>8} {t.skip:>8} {'$%.4f' % t.cost_before:>11} "
                     f"{'$%.4f' % t.cost_after:>11}")
    if p.reasons:
        lines.append("  sabablar:")
        for reason, n in sorted(p.reasons.items(), key=lambda x: (-x[1], x[0])):
            lines.append(f"    {n:>6}  {reason}")
    lines.append(f"  (control namunasi: sha256(item_id) % 100 < {p.control_pct}; qaytarish: "
                 f"python -m yadro reprocess --channel <username>)")
    return lines
