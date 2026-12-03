from datetime import datetime, timedelta, timezone

import pytest

from yadro.costs import CostGuard, day_start
from yadro.db.models import Analysis, ApiCall, QueueState
from yadro.llm.base import ProviderUnavailableError
from yadro.__main__ import main
from yadro_testkit import jpeg
from tier_helpers import all_sources_high  # noqa: F401 (fixture)

# These tests predate channel tiers: every test source is high (analysed in full).
pytestmark = pytest.mark.usefixtures("all_sources_high")

NEWS = ("Toshkent shahrida yangi bog' ochildi. Bog'da yuzlab daraxtlar ekildi, sayr yo'laklari va bolalar "
        "maydonchalari qurildi va unda shahar aholisi ham ishtirok etdi.")


def paid_call(app, usd: float, when: datetime) -> None:
    with app.Session.begin() as s:
        s.add(ApiCall(stage="legal", provider="mock", model="m", request_hash=f"h{usd}{when}", cost_usd=usd,
                      status="ok", created_at=when))


async def test_run_limit_stops_cleanly_and_leaves_items_pending(app, door, settings):
    settings.queue.concurrency = 1
    ids = [door.add_item(f"MELBET promokod: BONUS{n} — 200% bonus! Reklama", images=[jpeg()]) for n in range(4)]
    report = await app.runner(max_cost_usd=1e-9).run_batch(10)
    assert report.done == 1 and report.released == 3 and "run cost limit" in report.stopped
    assert sorted(door.status(i) for i in ids) == ["done", "pending", "pending", "pending"]


async def test_daily_limit_blocks_the_batch_before_claiming(app, door, settings):
    settings.budget.max_cost_usd_per_day = 1.0
    paid_call(app, 0.6, datetime.now(timezone.utc))
    paid_call(app, 0.5, day_start() - timedelta(minutes=1))  # yesterday does not count
    item = door.add_item(NEWS, images=[jpeg()])
    report = await app.runner().run_batch(5)
    assert report.claimed == 1 and report.done == 1  # 0.6 < 1.0: still allowed
    paid_call(app, 0.5, datetime.now(timezone.utc))
    other = door.add_item(NEWS + " 2", images=[jpeg()])
    report = await app.runner().run_batch(5)
    assert report.claimed == 0 and "daily cost limit" in report.stopped
    assert door.status(other) == "pending" and door.status(item) == "done"


async def test_minimal_daily_cap_defers_paid_review_and_still_screens_locally(app, door, settings, mock_provider):
    settings.analysis.mode = "minimal"
    settings.budget.max_cost_usd_per_day = 1.0  # settings.yaml may set 0 (= no daily cap)
    paid_call(app, settings.budget.max_cost_usd_per_day, datetime.now(timezone.utc))
    risky = door.add_item("MELBET promokod: BONUS100 — 200% bonus!\nReklama")
    ordinary = door.add_item(NEWS, missing=[{"status": "queued", "downloadable": True}])
    report = await app.runner().run_batch(2)
    assert (report.done, report.deferred, report.failed) == (1, 1, 0)
    assert door.status(ordinary) == "done" and door.status(risky) == "pending"
    assert not mock_provider.calls
    with app.Session() as s:
        state = s.get(QueueState, ("telegram", risky))
        assert state.next_attempt_at == day_start() + timedelta(days=1)
        assert state.attempts == 0


async def test_minimal_quota_subsequent_items_wait_without_model_calls(app, door, settings, mock_provider):
    settings.analysis.mode = "minimal"
    risky = [door.add_item(f"MELBET promokod: BONUS{n} — 200% bonus!\nReklama") for n in range(3)]
    ordinary = door.add_item(NEWS)

    def quota(_):
        raise ProviderUnavailableError("daily quota exhausted: HTTP 429")

    mock_provider.handlers["legal_minimal"] = quota
    runner = app.runner()
    report = await runner.run_batch(10)
    assert (report.done, report.deferred, report.failed) == (1, 3, 0)
    assert len(mock_provider.calls) == 1
    assert door.status(ordinary) == "done" and all(door.status(item) == "pending" for item in risky)
    assert (await runner.run_batch(10, ids=risky)).claimed == 0
    with app.Session() as s:
        statuses = sorted(a.status for a in s.query(Analysis).all())
        assert statuses == ["deferred", "done"]
        assert all(s.get(QueueState, ("telegram", item)).attempts == 0 for item in risky)


def test_guard_reports_run_before_day(app):
    now = datetime.now(timezone.utc)
    guard = CostGuard(app.Session, max_run_usd=0.5, max_day_usd=0.7, run_started=now - timedelta(seconds=1))
    assert guard.exceeded() is None
    paid_call(app, 0.6, now)
    assert "run cost limit" in guard.exceeded()
    guard.max_run_usd = 0
    assert guard.exceeded() is None
    paid_call(app, 0.2, now)
    assert "daily cost limit" in guard.exceeded()


def test_backlog_run_needs_a_cap_and_a_yes(capsys):
    assert main(["run-once", "--limit", "5000"]) == 2
    assert "--max-cost" in capsys.readouterr().err
    assert main(["run-once", "--limit", "5000", "--max-cost", "3"]) == 2
