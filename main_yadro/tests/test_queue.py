import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from yadro.app import AlreadyRunning, single_instance
from yadro.db.models import Analysis, QueueState
from yadro.llm.base import ProviderUnavailableError
from yadro_testkit import jpeg
from tier_helpers import all_sources_high  # noqa: F401 (fixture)

# These tests predate channel tiers: every test source is high (analysed in full).
pytestmark = pytest.mark.usefixtures("all_sources_high")


def analyses(app):
    with app.Session() as s:
        return s.scalars(select(Analysis).order_by(Analysis.id)).all()


async def test_claim_complete(app, door):
    a = door.add_item("MELBET promokod: BONUS100. Reklama")
    b = door.add_item("Oddiy yangilik: ob-havo")
    report = await app.runner().run_batch(10)
    assert (report.claimed, report.done) == (2, 2)
    assert door.status(a) == door.status(b) == "done"
    assert {x.status for x in analyses(app)} == {"done"}
    assert (await app.runner().run_batch(10)).claimed == 0  # nothing left


async def test_edit_during_analysis_supersedes(app, door, mock_provider):
    item = door.add_item("Smartfonlar 0% ga nasiya! Reklama")
    original = mock_provider.handlers["classify"]

    def classify_and_edit(request):
        door.edit(item, "Smartfonlar 0% ga nasiya, 24 oyga! Reklama")  # the parser records an edit meanwhile
        return original(request)

    mock_provider.handlers["classify"] = classify_and_edit
    report = await app.runner().run_batch(10)
    assert report.superseded == 1 and report.done == 0
    assert door.status(item) == "pending"
    assert analyses(app)[0].status == "superseded"
    mock_provider.handlers["classify"] = original
    report = await app.runner().run_batch(10)
    assert report.done == 1 and door.status(item) == "done"
    latest = analyses(app)[-1]
    assert latest.evidence_snapshot_id == "2" and "24 oyga" in latest.combined_text


async def test_failures_back_off_then_error(app, door, mock_provider):
    item = door.add_item("1XBET promokod. Reklama")

    def boom(request):
        raise ValueError("model went mad")

    mock_provider.handlers["classify"] = boom
    q = app.queue()
    now = datetime.now(timezone.utc)
    for attempt in (1, 2):
        report = await app.runner().run_batch(10)
        assert report.failed == 1 and door.status(item) == "pending"
        with app.Session() as s:
            st = s.get(QueueState, ("telegram", item))
            assert st.attempts == attempt and "model went mad" in st.last_error
            assert st.next_attempt_at > now
        assert q.claim(10) == []  # still backing off
        with app.Session.begin() as s:
            s.get(QueueState, ("telegram", item)).next_attempt_at = now - timedelta(seconds=1)
    report = await app.runner().run_batch(10)
    assert report.errored == 1 and door.status(item) == "error"
    assert [a.status for a in analyses(app)] == ["error", "error", "error"]


async def test_provider_outage_does_not_consume_attempts(app, door, mock_provider):
    items = [door.add_item(f"MELBET promokod {n}. Reklama") for n in range(3)]

    def down(request):
        raise ProviderUnavailableError("401 bad key")

    mock_provider.handlers["classify"] = down
    app.settings.queue.concurrency = 1
    app.settings.queue.provider_error_streak = 2
    report = await app.runner().run_batch(10)
    assert report.stopped and report.released == 3 and report.failed == 0
    assert all(door.status(i) == "pending" for i in items)
    with app.Session() as s:
        assert all((s.get(QueueState, ("telegram", i)).attempts or 0) == 0 for i in items)


async def test_recovery_after_crash(app, door):
    item = door.add_item("Reklama matni")
    q = app.queue()
    assert [c.item_id for c in q.claim(5)] == [item]
    with app.Session.begin() as s:
        s.add(Analysis(item_id=item, gate="telegram", status="running", trigger="queue"))
    counts = q.recover()
    assert counts == {"pending": 1, "error": 0} and door.status(item) == "pending"
    assert analyses(app)[0].status == "error"
    with app.Session() as s:
        assert s.get(QueueState, ("telegram", item)).attempts == 1


async def test_waits_for_videos_the_door_is_downloading(app, door):
    fresh = door.add_item("Video reklama", missing=[{"status": "queued", "downloadable": True}],
                          fetched_minutes_ago=10)
    old = door.add_item("Eski video reklama", missing=[{"status": "queued", "downloadable": True}],
                        fetched_minutes_ago=600)
    claimed = [c.item_id for c in app.queue().claim(10)]
    assert claimed == [old] and fresh not in claimed


async def test_dry_run_leaves_statuses(app, door):
    item = door.add_item("MELBET promokod. Reklama", images=[jpeg()])
    report = await app.runner().run_batch(5, dry_run=True)
    assert report.done == 1 and door.status(item) == "pending"
    assert analyses(app)[0].trigger == "dry"


async def test_cancel_releases_claims(app, door, mock_provider):
    item = door.add_item("MELBET promokod. Reklama")
    started = asyncio.Event()

    async def slow_generate(request):
        started.set()
        await asyncio.sleep(10)

    mock_provider.generate = slow_generate
    task = asyncio.create_task(app.runner().run_batch(5))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert door.status(item) == "pending"
    assert analyses(app)[0].status == "error"


def test_single_instance(settings):
    settings.ensure_dirs()
    with single_instance(settings):
        with pytest.raises(AlreadyRunning):
            with single_instance(settings):
                pass
