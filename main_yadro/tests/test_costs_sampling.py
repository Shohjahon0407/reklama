import pytest
from sqlalchemy import select

from yadro.costs import record_run, utcnow
from yadro.db.models import Cost
from yadro.sampling import load_pending, stratified
from yadro_testkit import jpeg
from tier_helpers import all_sources_high  # noqa: F401 (fixture)

# These tests predate channel tiers: every test source is high (analysed in full).
pytestmark = pytest.mark.usefixtures("all_sources_high")

NEWS = ("Toshkent shahrida yangi bog' ochildi. Bog'da yuzlab daraxtlar ekildi, sayr yo'laklari va bolalar "
        "maydonchalari qurildi va unda shahar aholisi ham ishtirok etdi.")


async def test_each_run_records_its_cost(app, door):
    door.add_item("MELBET promokod: BONUS100 — 200% bonus! Reklama", images=[jpeg()])
    door.add_item(NEWS, images=[jpeg()])
    started = utcnow()
    report = await app.runner().run_batch(10)
    assert report.done == 2
    row = record_run(app.Session, "run-once", started, "queue", note="test")
    assert row.items == 2 and row.api_calls >= 4 and row.cost_usd >= 0
    assert set(row.by_stage) >= {"classify", "vision", "legal"} and row.by_model
    assert "tiers" in row.note and "full=1" in row.note and "cheap=1" in row.note
    assert record_run(app.Session, "run-once", utcnow(), "queue") is None
    with app.Session() as s:
        assert len(s.scalars(select(Cost)).all()) == 1


async def test_stratified_sample_covers_categories_then_fills_at_random(app, door, settings):
    gambling = [door.add_item(f"MELBET da tikish #{n}") for n in range(3)]
    finance = [door.add_item(f"Smartfonlar 0% ga nasiya, {n} oy") for n in range(3)]
    neutral = [door.add_item(f"{NEWS} {n}") for n in range(6)]
    q = app.queue()
    sample = stratified(load_pending(q, q.pending_refs()), app.knowledge, limit=7, per_category=2)
    assert sample.pending == 12 and len(sample.ids) == 7 and len(set(sample.ids)) == 7
    assert sample.per_category["GAMBLING"] == 2 and sample.per_category["FINANCE"] == 2
    assert sum(i in gambling for i in sample.ids) >= 2 and sum(i in finance for i in sample.ids) >= 2
    assert sample.random_fill == 7 - sum(sample.per_category.values())
    again = stratified(load_pending(q, q.pending_refs()), app.knowledge, limit=7, per_category=2)
    assert again.ids == sample.ids  # seeded

    door.set_status(neutral[0], "done")
    claims = q.claim_ids([neutral[0], neutral[1], gambling[0]])
    assert [c.item_id for c in claims] == [neutral[1], gambling[0]]
    assert door.status(neutral[1]) == "processing" and door.status(neutral[0]) == "done"


async def test_run_batch_with_ids_analyses_exactly_those(app, door):
    ids = [door.add_item(f"{NEWS} {n}") for n in range(4)]
    report = await app.runner().run_batch(10, ids=[ids[2], ids[0]])
    assert report.claimed == 2 and report.done == 2
    assert [door.status(i) for i in ids] == ["done", "pending", "done", "pending"]
