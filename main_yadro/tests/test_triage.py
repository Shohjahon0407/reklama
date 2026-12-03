import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from main_yadro.readers import door1
from yadro import triage as triage_mod
from yadro.db.models import Analysis, ApiCall
from yadro.knowledge import load_knowledge
from yadro.triage import is_control, triage
from yadro_testkit import jpeg

NEWS = ("Toshkent shahrida yangi bog' ochildi. Bog'da yuzlab daraxtlar ekildi, sayr yo'laklari va bolalar "
        "maydonchalari qurildi. Hokimlik ma'lumotiga ko'ra, loyiha ikki yil davom etdi va unda shahar aholisi "
        "ham ishtirok etdi. Mutaxassislar bog' shaharning ekologik holatini yaxshilashini ta'kidlamoqda. "
        "Ochilish marosimida shahar faollari, talabalar va maktab o'quvchilari qatnashdi. Kelgusi yilda "
        "shaharning boshqa tumanlarida ham shunday bog'lar barpo etilishi rejalashtirilgan.")


def load(door, text_, **kw):
    item_id = door.add_item(text_, **kw)
    return door1.load_items([item_id], data_dir=door.root)[0]


def test_reads_are_read_only_and_only_mark_status_writes(door):
    item_id = door.add_item("Salom", entities=[{"type": "phone", "value": "+998901234567"}])
    url = f"sqlite:///{door.path}"
    with door1._engine(url).connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM items")).scalar() == 1
        with pytest.raises(OperationalError, match="readonly"):
            conn.execute(text("UPDATE items SET text = 'x'"))
    assert door1.load_items([item_id], data_dir=door.root)[0].text == "Salom"
    assert door1.mark_status(item_id, "processing", expect="pending", data_dir=door.root)
    assert door.status(item_id) == "processing"
    src = door1.list_sources(data_dir=door.root)[0]
    assert src["username"] == "testkanal" and src["items"] == 1
    assert door1.source_posts(src["id"], data_dir=door.root)[0]["entities"] == [("phone", "+998901234567")]
    assert door1.item_sources([item_id], data_dir=door.root) == {item_id: src["id"]}


@pytest.mark.parametrize("text_,kw,tier,reason", [
    ("Pramokod: KUPON100", {"entities": [{"type": "promo_code", "value": "KUPON100"}]}, "full", "entity:promo_code"),
    ("Yangi ilova", {"entities": [{"type": "file_name", "value": "KUPON100. .apk"}]}, "full", "installer:"),
    ("Bu saytda oyiga 1000$ daromat qilasiz", {}, "full", "text:dollar+daromad"),
    ("Smartfonlar nasiyaga, 12 oy", {}, "full", "text:nasiya"),
    ("Umra safariga yozilish boshlandi", {}, "full", "text:umra"),
    ("Kia Sportage sotuvda.\n\nReklama", {}, "full", "ad_marker:reklama"),
    ("MELBET promokod bilan 200% bonus", {}, "full", "rule:GAMBLING_01"),
    ("Yangi kolleksiya", {"images": [jpeg()]}, "full", "banner"),
    (NEWS, {"images": [jpeg()]}, "cheap", "has media"),
    ("Do'konimizda aksiya: arzon narxlar, batafsil @shop_uz",
     {"entities": [{"type": "tg_username", "value": "@shop_uz", "raw": "@shop_uz"}]}, "cheap", "commercial words"),
    (NEWS, {}, "skip", "long news text"),
    ("Ob-havo: ertaga yomg'ir", {"entities": [{"type": "forward_source", "value": "meteouz"}]}, "skip", "repost"),
])
def test_tiers(door, settings, text_, kw, tier, reason):
    t = triage(load(door, text_, **kw), load_knowledge(settings.knowledge_dir), control_pct=0)
    assert t.tier == tier, t
    assert any(reason in r for r in t.reasons), t.reasons


def test_media_is_never_skipped_and_empty_posts_are(door, settings):
    k = load_knowledge(settings.knowledge_dir)
    deferred = load(door, NEWS, missing=[{"type": "video", "status": "deferred", "downloadable": True}])
    assert triage(deferred, k, control_pct=0).tier != "skip"
    assert triage(load(door, "   "), k, control_pct=0).tier == "skip"


def test_control_sample_is_deterministic():
    ids = [f"item-{n}" for n in range(2000)]
    picked = [i for i in ids if is_control(i, 5)]
    assert 60 <= len(picked) <= 140
    assert picked == [i for i in ids if is_control(i, 5)]
    assert not any(is_control(i, 0) for i in ids)


async def analyze(app, door, item_id, trigger="queue"):
    item = door1.load_items([item_id], data_dir=door.root)[0]
    return await app.pipeline.analyze(item, trigger=trigger)


def analysis(app, aid) -> Analysis:
    with app.Session() as s:
        return s.get(Analysis, aid)


def calls(app, aid) -> list[str]:
    with app.Session() as s:
        return [c.stage for c in s.scalars(select(ApiCall).where(ApiCall.analysis_id == aid))]


async def test_skip_writes_an_analysis_without_model_calls(app, door, settings, mock_provider):
    settings.triage.control_pct = 0
    out = await analyze(app, door, door.add_item(NEWS))
    a = analysis(app, out.analysis_id)
    assert out.tier == "skip" and a.status == "done" and a.triage_tier == "skip" and a.triage_control is False
    assert a.risk_level == "none" and a.is_ad is None and a.summary_uz.startswith("triage: o'tkazildi")
    assert mock_provider.calls == [] and calls(app, a.id) == []
    assert a.prefilter["flags"]["ad_marker"] is False and a.stages["triage"]["applied"] is True


async def test_cheap_classifies_text_only_and_leaves_media(app, door, mock_provider):
    out = await analyze(app, door, door.add_item(NEWS, images=[jpeg()]))
    a = analysis(app, out.analysis_id)
    assert out.tier == "cheap" and a.triage_tier == "cheap" and a.is_ad is False
    assert calls(app, a.id) == ["classify"] and not mock_provider.calls_for("vision")
    assert a.media_not_analyzed and a.media_gaps[0]["reason"] == "triage: cheap (media not analysed)"
    assert a.stages["cheap"]["escalated"] is False and "media tahlil qilinmadi" in a.summary_uz


async def test_cheap_escalates_to_full_when_it_looks_like_an_ad(app, door, mock_provider):
    item = door.add_item("Do'konimizda aksiya: arzon narxlar, batafsil @shop_uz",
                         entities=[{"type": "tg_username", "value": "@shop_uz", "raw": "@shop_uz"}])
    out = await analyze(app, door, item)
    a = analysis(app, out.analysis_id)
    assert out.tier == "full" and a.triage_tier == "cheap"
    assert a.stages["cheap"]["escalated"] is True and "extract" in a.stages
    # same text-only material: the full path's classification is a response-cache hit, not a new call
    assert len(mock_provider.calls_for("classify")) == 1 and a.is_ad is True
    with app.Session() as s:
        cached = s.scalars(select(ApiCall.from_cache).where(ApiCall.analysis_id == a.id,
                                                            ApiCall.stage == "classify")).all()
    assert sorted(cached) == [False, True]


async def test_manual_runs_ignore_triage_but_record_it(app, door, mock_provider):
    out = await analyze(app, door, door.add_item(NEWS), trigger="manual")
    a = analysis(app, out.analysis_id)
    assert out.tier == "full" and a.triage_tier == "skip" and a.stages["triage"]["applied"] is False
    assert mock_provider.calls_for("classify")


async def test_control_items_run_in_full(app, door, mock_provider, monkeypatch):
    monkeypatch.setattr(triage_mod, "is_control", lambda item_id, pct: True)
    out = await analyze(app, door, door.add_item(NEWS))
    a = analysis(app, out.analysis_id)
    assert out.tier == "full" and a.triage_tier == "skip" and a.triage_control is True
    assert mock_provider.calls_for("classify")


async def test_no_precedent_is_stored_as_sql_null(app, door):
    out = await analyze(app, door, door.add_item(NEWS, images=[jpeg()]))
    with app.Session() as s:
        raw = s.execute(text("SELECT precedent_hits IS NULL, triage_reasons FROM analyses WHERE id = :i"),
                        {"i": out.analysis_id}).one()
    assert raw[0] == 1 and raw[1].startswith("[")
