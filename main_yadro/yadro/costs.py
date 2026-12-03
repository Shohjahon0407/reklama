"""One `costs` row per analysis run (run-once, a daemon batch, a dry run): what it cost and where."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from yadro.db.models import Analysis, ApiCall, Cost


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def day_start(now: datetime | None = None) -> datetime:
    now = (now or utcnow()).astimezone(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def spent_since(Session: sessionmaker, since: datetime) -> float:
    """USD of every recorded paid call (LLM and STT) since `since`, whatever run made it."""
    with Session() as s:
        return float(s.scalar(select(func.coalesce(func.sum(ApiCall.cost_usd), 0.0))
                              .where(ApiCall.created_at >= since)) or 0.0)


@dataclass
class CostGuard:
    """Stops a batch before it starts an item once the run or the UTC day has spent its limit.
    Items already being analysed finish (their calls are under way); the rest stay pending."""

    Session: sessionmaker
    max_run_usd: float
    max_day_usd: float
    run_started: datetime

    def exceeded(self, now: datetime | None = None) -> str | None:
        run = spent_since(self.Session, self.run_started)
        if self.max_run_usd and run >= self.max_run_usd:
            return f"run cost limit ${self.max_run_usd:.2f} reached (spent ${run:.4f})"
        if self.max_day_usd:
            today = spent_since(self.Session, day_start(now))
            if today >= self.max_day_usd:
                return f"daily cost limit ${self.max_day_usd:.2f} reached (spent today ${today:.4f})"
        return None


def record_run(Session: sessionmaker, trigger: str, started_at: datetime, analysis_trigger: str,
               gate: str | None = None, note: str | None = None) -> Cost | None:
    """Aggregates the analyses this process started since `started_at` (the single-instance lock
    means no other process creates analyses with this trigger meanwhile). None when nothing ran."""
    with Session.begin() as s:
        ids_q = select(Analysis.id).where(Analysis.started_at >= started_at, Analysis.trigger == analysis_trigger)
        if gate:
            ids_q = ids_q.where(Analysis.gate == gate)
        ids = list(s.scalars(ids_q))
        if not ids:
            return None
        rows = s.execute(
            select(ApiCall.stage, ApiCall.model, func.count(), func.coalesce(func.sum(ApiCall.cost_usd), 0.0),
                   func.coalesce(func.sum(ApiCall.tokens_in), 0),
                   func.coalesce(func.sum(ApiCall.tokens_out + ApiCall.thinking_tokens), 0),
                   func.coalesce(func.sum(ApiCall.cached_tokens), 0),
                   func.coalesce(func.sum(ApiCall.from_cache), 0))
            .where(ApiCall.analysis_id.in_(ids)).group_by(ApiCall.stage, ApiCall.model)
        ).all()
        tiers = dict(s.execute(select(Analysis.triage_tier, func.count()).where(Analysis.id.in_(ids))
                               .group_by(Analysis.triage_tier)).all())
        by_stage: dict[str, dict] = {}
        by_model: dict[str, dict] = {}
        total = {"calls": 0, "cost": 0.0, "in": 0, "out": 0, "cached": 0}
        for stage, model, n, cost, tin, tout, cached, hits in rows:
            for bucket, key in ((by_stage, stage), (by_model, model)):
                b = bucket.setdefault(key, {"calls": 0, "cache_hits": 0, "cost_usd": 0.0, "tokens_in": 0,
                                            "tokens_out": 0})
                b["calls"] += n
                b["cache_hits"] += int(hits)
                b["cost_usd"] = round(b["cost_usd"] + float(cost), 6)
                b["tokens_in"] += int(tin)
                b["tokens_out"] += int(tout)
            total["calls"] += n
            total["cost"] += float(cost)
            total["in"] += int(tin)
            total["out"] += int(tout)
            total["cached"] += int(cached)
        row = Cost(trigger=trigger, started_at=started_at, finished_at=utcnow(), items=len(ids),
                   api_calls=total["calls"], tokens_in=total["in"], tokens_out=total["out"],
                   cached_tokens=total["cached"], cost_usd=round(total["cost"], 6), by_stage=by_stage,
                   by_model=by_model,
                   note="; ".join(x for x in (note, "tiers " + ", ".join(f"{k or '-'}={v}" for k, v in
                                                                         sorted(tiers.items(), key=str)))
                                  if x))
        s.add(row)
        s.flush()
        s.expunge(row)
        return row
