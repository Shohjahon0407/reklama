"""Queue over the door databases.

Protocol (door databases only ever get analysis_status changes, all compare-and-set):
  claim     pending -> processing
  complete  processing -> done, only while the analysed snapshot is still the latest one;
            otherwise the door recorded an edit meanwhile: back to pending, analysis superseded
  fail      processing -> pending (with backoff) or error after max_attempts
  release   processing -> pending without counting an attempt (provider down, shutdown)
  policy    pending -> skipped_by_policy for posts the channel tier excludes (yadro/policy.py), unless a
            person put the item back (queue_state.policy_override)
Attempt counters, claim times and backoff live in core.db (queue_state).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import sessionmaker

from main_yadro import readers
from yadro.config import Settings
from yadro.costs import CostGuard, day_start
from yadro.db.models import Analysis, QueueState
from yadro.knowledge import Knowledge, load_knowledge
from yadro.llm.base import ProviderUnavailableError
from yadro.pipeline import Pipeline
from yadro.policy import SKIPPED, Policy

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


@dataclass(frozen=True)
class Claim:
    gate: str
    item_id: str
    snapshot_id: str


@dataclass
class BatchReport:
    claimed: int = 0
    done: int = 0
    superseded: int = 0
    failed: int = 0
    errored: int = 0  # reached max attempts
    released: int = 0
    deferred: int = 0
    skipped_by_policy: int = 0
    cost_usd: float = 0.0
    stopped: str | None = None
    outcomes: list = field(default_factory=list)


class PaidReviewDeferred(Exception):
    def __init__(self, reason: str, retry_at: datetime):
        super().__init__(reason)
        self.retry_at = retry_at


class Queue:
    def __init__(self, settings: Settings, session_factory: sessionmaker, gate: str = "telegram",
                 knowledge: Callable[[], Knowledge] | None = None):
        self.settings = settings
        self.Session = session_factory
        self.gate = gate
        self.reader = readers.door(gate)
        self.kw = settings.door_kwargs(gate)
        self._knowledge_fn = knowledge
        self._knowledge: Knowledge | None = None
        self.policy = Policy(settings, self.knowledge)
        self.policy_skipped = 0  # items this queue marked skipped_by_policy while claiming

    @property
    def video_wait(self) -> timedelta:
        if self.settings.analysis.mode_for(self.gate) == "minimal":
            return timedelta()
        return timedelta(minutes=self.settings.queue.video_wait_minutes)

    def knowledge(self) -> Knowledge:
        if self._knowledge_fn is not None:
            return self._knowledge_fn()
        if self._knowledge is None:
            self._knowledge = load_knowledge(self.settings.knowledge_dir)
        return self._knowledge

    # --- channel tier policy --------------------------------------------------------------

    def excluded(self, refs, states: dict) -> dict[str, str]:
        """item_id -> reason for the refs the channel tier policy excludes. Only items of control/off
        channels without an override are loaded (high-tier refs cost nothing)."""
        if not self.settings.policy.enforce_on_claim:
            return {}
        need = {}
        for ref in refs:
            st = states.get(ref.item_id)
            if self.policy.quick(ref.item_id, ref.source_tier, bool(st and st.policy_override)) is None:
                need[ref.item_id] = ref.source_tier
        out = {}
        if need:
            for item in self.reader.load_items(list(need), **self.kw):
                d = self.policy.decide(item, need[item.item_id])
                if not d.keep:
                    out[item.item_id] = d.reason
        return out

    def set_override(self, ids: list[str]) -> None:
        """A person put these items back: the tier policy must not skip them again."""
        for item_id in ids:
            self._upsert(item_id, policy_override=True)

    # --- recovery -------------------------------------------------------------------------

    def recover(self, now: datetime | None = None) -> dict[str, int]:
        """Items left in `processing` belong to a run that died (single-instance lock): count an
        attempt and put them back. Analyses left `running` are marked interrupted."""
        now = now or utcnow()
        counts = {"pending": 0, "error": 0}
        for item_id in self.reader.ids_by_status("processing", **self.kw):
            state = self._state(item_id)
            attempts = (state.attempts if state else 0) + 1
            status = self._back_off(item_id, None, attempts, "interrupted (process stopped during analysis)", now)
            counts[status] += 1
        with self.Session.begin() as s:
            s.execute(update(Analysis).where(Analysis.status == "running", Analysis.gate == self.gate)
                      .values(status="error", error="interrupted", finished_at=now))
        if counts["pending"] or counts["error"]:
            log.warning("recovered interrupted items: %s", counts)
        return counts

    # --- claiming -------------------------------------------------------------------------

    def claim(self, limit: int, now: datetime | None = None) -> list[Claim]:
        now = now or utcnow()
        wait = self.video_wait
        claimed: list[Claim] = []
        after = None
        while len(claimed) < limit:
            refs = self.reader.list_pending(limit=200, after=after, **self.kw)
            if not refs:
                break
            states = self._states([r.item_id for r in refs])
            excluded = self.excluded(refs, states)
            for ref in refs:
                if ref.item_id in excluded:
                    if self.reader.mark_status(ref.item_id, SKIPPED, expect="pending", **self.kw):
                        self.policy_skipped += 1
                        log.info("skipped_by_policy %s (@%s, %s): %s", ref.item_id, ref.source_username,
                                 ref.source_tier, excluded[ref.item_id])
                    continue
                st = states.get(ref.item_id)
                if st and st.next_attempt_at and st.next_attempt_at > now and st.snapshot_id == ref.snapshot_id:
                    continue  # backing off after an error on this very version
                if ref.waiting_videos and now - _parse_ts(ref.fetched_at) < wait:
                    continue  # the door is still downloading its videos
                if not self.reader.mark_status(ref.item_id, "processing", expect="pending", **self.kw):
                    continue
                self._upsert(ref.item_id, snapshot_id=ref.snapshot_id, claimed_at=now, next_attempt_at=None,
                             reset_attempts_if_new_snapshot=True)
                claimed.append(Claim(self.gate, ref.item_id, ref.snapshot_id))
                if len(claimed) >= limit:
                    break
            after = (refs[-1].fetched_at, refs[-1].item_id)
        return claimed

    def claim_ids(self, ids: list[str], now: datetime | None = None) -> list[Claim]:
        """Claims exactly these items (those still pending), e.g. a stratified sample."""
        now = now or utcnow()
        claimed = []
        states = self._states(ids)
        for item_id, (status, snapshot_id) in self.reader.statuses(list(ids), **self.kw).items():
            if status != "pending" or snapshot_id is None:
                continue
            state = states.get(item_id)
            if state and state.snapshot_id == snapshot_id and state.next_attempt_at and state.next_attempt_at > now:
                continue
            if not self.reader.mark_status(item_id, "processing", expect="pending", **self.kw):
                continue
            self._upsert(item_id, snapshot_id=snapshot_id, claimed_at=now, next_attempt_at=None,
                         reset_attempts_if_new_snapshot=True)
            claimed.append(Claim(self.gate, item_id, snapshot_id))
        order = {i: n for n, i in enumerate(ids)}
        return sorted(claimed, key=lambda c: order.get(c.item_id, 0))

    def pending_refs(self, now: datetime | None = None) -> list:
        """Every pending item that claim() could take now (not backing off, videos not awaited)."""
        now = now or utcnow()
        wait = self.video_wait
        out, after = [], None
        while True:
            refs = self.reader.list_pending(limit=500, after=after, **self.kw)
            if not refs:
                return out
            states = self._states([r.item_id for r in refs])
            excluded = self.excluded(refs, states)
            for ref in refs:
                if ref.item_id in excluded:
                    continue
                st = states.get(ref.item_id)
                if st and st.next_attempt_at and st.next_attempt_at > now and st.snapshot_id == ref.snapshot_id:
                    continue
                if ref.waiting_videos and now - _parse_ts(ref.fetched_at) < wait:
                    continue
                out.append(ref)
            after = (refs[-1].fetched_at, refs[-1].item_id)

    def peek(self, limit: int, now: datetime | None = None) -> list[str]:
        """Ids that claim() would take, without claiming (dry runs)."""
        now = now or utcnow()
        if self.settings.analysis.mode_for(self.gate) == "minimal":
            return [ref.item_id for ref in self.pending_refs(now)[:limit]]
        wait = self.video_wait
        out = []
        refs = self.reader.list_pending(limit=max(limit * 3, 50), **self.kw)
        excluded = self.excluded(refs, self._states([r.item_id for r in refs]))
        for ref in refs:
            if ref.item_id in excluded:
                continue
            if ref.waiting_videos and now - _parse_ts(ref.fetched_at) < wait:
                continue
            out.append(ref.item_id)
            if len(out) >= limit:
                break
        return out

    # --- outcomes -------------------------------------------------------------------------

    def complete(self, claim: Claim, analysis_id: int) -> bool:
        ok = self.reader.mark_status(claim.item_id, "done", expect="processing", snapshot_id=claim.snapshot_id,
                                     **self.kw)
        if not ok:
            # The door recorded an edit (new snapshot, status reset to pending) while we were busy.
            self.reader.mark_status(claim.item_id, "pending", expect="processing", **self.kw)
        self._upsert(claim.item_id, claimed_at=None, last_analysis_id=analysis_id, attempts=0, last_error=None,
                     next_attempt_at=None)
        return ok

    def fail(self, claim: Claim, error: str, now: datetime | None = None) -> str:
        now = now or utcnow()
        state = self._state(claim.item_id)
        attempts = (state.attempts if state else 0) + 1
        return self._back_off(claim.item_id, claim.snapshot_id, attempts, error, now)

    def release(self, claim: Claim) -> None:
        self.reader.mark_status(claim.item_id, "pending", expect="processing", **self.kw)
        self._upsert(claim.item_id, claimed_at=None)

    def defer_paid_review(self, claim: Claim, problem: PaidReviewDeferred) -> None:
        self.reader.mark_status(claim.item_id, "pending", expect="processing", **self.kw)
        self._upsert(claim.item_id, claimed_at=None, snapshot_id=claim.snapshot_id,
                     next_attempt_at=problem.retry_at, last_error=f"Gemini: {problem}")

    # --- helpers --------------------------------------------------------------------------

    def _back_off(self, item_id: str, snapshot_id: str | None, attempts: int, error: str, now: datetime) -> str:
        q = self.settings.queue
        if attempts >= q.max_attempts:
            self.reader.mark_status(item_id, "error", expect="processing", **self.kw)
            self._upsert(item_id, attempts=attempts, last_error=error[:2000], claimed_at=None, next_attempt_at=None)
            return "error"
        minutes = q.backoff_minutes[min(attempts - 1, len(q.backoff_minutes) - 1)] if q.backoff_minutes else 0
        self.reader.mark_status(item_id, "pending", expect="processing", **self.kw)
        fields = dict(attempts=attempts, last_error=error[:2000], claimed_at=None,
                      next_attempt_at=now + timedelta(minutes=minutes))
        if snapshot_id:
            fields["snapshot_id"] = snapshot_id
        self._upsert(item_id, **fields)
        return "pending"

    def _state(self, item_id: str) -> QueueState | None:
        with self.Session() as s:
            return s.get(QueueState, (self.gate, item_id))

    def _states(self, ids: list[str]) -> dict[str, QueueState]:
        with self.Session() as s:
            rows = s.scalars(select(QueueState).where(QueueState.gate == self.gate, QueueState.item_id.in_(ids)))
            return {r.item_id: r for r in rows}

    def _upsert(self, item_id: str, reset_attempts_if_new_snapshot: bool = False, **fields) -> None:
        with self.Session.begin() as s:
            row = s.get(QueueState, (self.gate, item_id))
            if row is None:
                row = QueueState(gate=self.gate, item_id=item_id, attempts=0)
                s.add(row)
            elif reset_attempts_if_new_snapshot and fields.get("snapshot_id") not in (None, row.snapshot_id):
                row.attempts = 0
                row.last_error = None
            for k, v in fields.items():
                setattr(row, k, v)


class Runner:
    """Claims a batch, analyses it concurrently, settles every claim exactly once."""

    def __init__(self, settings: Settings, queue: Queue, pipeline: Pipeline, max_cost_usd: float | None = None):
        self.settings = settings
        self.queue = queue
        self.pipeline = pipeline
        self.max_cost_usd = max_cost_usd  # overrides budget.max_cost_usd_per_run (CLI --max-cost)
        self._paid_lock = asyncio.Lock()
        self._provider_pause: tuple[str, datetime] | None = None

    @asynccontextmanager
    async def _paid_slot(self, guard: CostGuard):
        async with self._paid_lock:
            now = utcnow()
            if self._provider_pause:
                reason, retry_at = self._provider_pause
                if now < retry_at:
                    raise PaidReviewDeferred(reason, retry_at)
            limit = guard.exceeded()
            if limit:
                retry_at = day_start(now) + timedelta(days=1) if limit.startswith("daily") else now + timedelta(minutes=5)
                raise PaidReviewDeferred(limit, retry_at)
            try:
                yield
            except ProviderUnavailableError as error:
                daily = "daily quota" in str(error)
                minutes = self.settings.analysis.quota_retry_minutes if daily else 5
                reason = "Gemini kunlik kvotasi tugagan" if daily else "Gemini vaqtincha javob bermayapti"
                retry_at = utcnow() + timedelta(minutes=minutes)
                self._provider_pause = reason, retry_at
                log.warning("%s; paid reviews resume after %s. %s", reason, retry_at.isoformat(), error)
                raise PaidReviewDeferred(reason, retry_at) from error

    async def run_batch(self, limit: int, dry_run: bool = False, ids: list[str] | None = None) -> BatchReport:
        """ids: analyse exactly these pending items (e.g. a stratified sample) instead of the oldest."""
        report = BatchReport()
        minimal = self.settings.analysis.mode_for(self.queue.gate) == "minimal"
        guard = CostGuard(self.queue.Session, self.max_cost_usd if self.max_cost_usd is not None
                          else self.settings.budget.max_cost_usd_per_run,
                          self.settings.budget.max_cost_usd_per_day, utcnow())
        analysis_kwargs = {"paid_slot": lambda: self._paid_slot(guard)} if minimal else {}
        if dry_run:
            ids = list(ids)[:limit] if ids is not None else self.queue.peek(limit)
            items = self.queue.reader.load_items(ids, **self.queue.kw)
            report.claimed = len(items)
            for out in await asyncio.gather(*(self.pipeline.analyze(i, trigger="dry", **analysis_kwargs) for i in items),
                                            return_exceptions=True):
                if isinstance(out, PaidReviewDeferred):
                    report.deferred += 1
                elif isinstance(out, BaseException):
                    report.failed += 1
                    log.error("dry run item failed: %r", out)
                else:
                    report.done += 1
                    report.cost_usd += out.cost_usd
                    report.outcomes.append(out)
            return report

        stop = None if minimal else guard.exceeded()
        if stop:
            report.stopped = stop
            log.warning("batch not started: %s; items stay pending", stop)
            return report
        skipped_before = self.queue.policy_skipped
        claims = self.queue.claim_ids(list(ids)[:limit]) if ids is not None else self.queue.claim(limit)
        report.skipped_by_policy = self.queue.policy_skipped - skipped_before
        report.claimed = len(claims)
        if not claims:
            return report
        items = {i.item_id: i for i in self.queue.reader.load_items([c.item_id for c in claims], **self.queue.kw)}
        sem = asyncio.Semaphore(self.settings.queue.concurrency)
        streak = 0

        async def one(claim: Claim):
            nonlocal streak
            async with sem:
                if not minimal and not report.stopped:
                    limit_hit = guard.exceeded()
                    if limit_hit:
                        report.stopped = limit_hit
                        log.warning("stopping the batch: %s; unstarted items stay pending", limit_hit)
                if report.stopped:
                    self.queue.release(claim)
                    report.released += 1
                    return
                item = items.get(claim.item_id)
                if item is None:
                    self.queue.release(claim)
                    report.released += 1
                    return
                try:
                    out = await asyncio.wait_for(self.pipeline.analyze(item, trigger="queue", **analysis_kwargs),
                                                 self.settings.queue.item_timeout_sec)
                except PaidReviewDeferred as problem:
                    self.queue.defer_paid_review(claim, problem)
                    report.deferred += 1
                    return
                except ProviderUnavailableError as e:
                    streak += 1
                    self.queue.release(claim)
                    report.released += 1
                    if streak >= self.settings.queue.provider_error_streak or "daily quota" in str(e):
                        report.stopped = f"provider unavailable: {e}"
                    return
                except asyncio.CancelledError:
                    self.queue.release(claim)
                    raise
                except Exception as e:
                    log.exception("item %s failed", claim.item_id)
                    status = self.queue.fail(claim, f"{type(e).__name__}: {e}")
                    report.failed += 1
                    report.errored += status == "error"
                    return
                streak = 0
                report.cost_usd += out.cost_usd
                report.outcomes.append(out)
                if self.queue.complete(claim, out.analysis_id):
                    report.done += 1
                else:
                    self.pipeline.mark_superseded(out.analysis_id)
                    report.superseded += 1

        await asyncio.gather(*(one(c) for c in claims))
        return report
