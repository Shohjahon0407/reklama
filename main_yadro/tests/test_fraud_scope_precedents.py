import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from main_yadro.core_contract import CoreInput, EntityRef
from main_yadro.readers import door1
from yadro.app import App
from yadro.config import YADRO_ROOT
from yadro.db.models import Analysis, SourceScope
from yadro.funnel import parse_landing
from yadro.knowledge import check_knowledge, load_knowledge
from yadro.precedents import Precedents
from yadro.scope import assess, compute_all
from yadro.triage import triage

FUNNEL = Path(__file__).parent / "fixtures" / "funnel"
FRAUD_TEXT = "Bu saytda oyiga 1000-2000$ daromat qilasiz! Referal havolam: https://tronpick.io/?ref=sherzod88"
FRAUD_ENTITIES = [
    {"type": "url", "value": "https://tronpick.io/?ref=sherzod88"},
    {"type": "domain", "value": "tronpick.io"},
    {"type": "ref_link", "value": "https://tronpick.io/?ref=sherzod88"},
    {"type": "affiliate_id", "value": "tronpick:sherzod88"},
]


@pytest.fixture
def real_app(tmp_path, settings, mock_provider, mock_stt):
    root = tmp_path / "real_knowledge"
    shutil.copytree(YADRO_ROOT / "knowledge", root)
    settings.knowledge_dir = root
    a = App(settings, provider="mock", allow_mock=True, stt_chain=[mock_stt])
    a._provider = mock_provider
    yield a
    a.close()


def core_input(text="", username="testkanal", title=None, entities=(), extras=None) -> CoreInput:
    return CoreInput(item_id="x1", gate="telegram", source={"username": username, "title": title}, url=None,
                     text=text, media=[], entities=[EntityRef(**e) for e in entities],
                     posted_at=None, fetched_at=datetime.now(timezone.utc), evidence_snapshot_id="1",
                     extras=extras or {})


def test_shipped_fraud_invest_and_bad_rules_pass_the_check():
    root = YADRO_ROOT / "knowledge"
    assert [p for p in check_knowledge(root) if p.level == "error"] == []
    k = load_knowledge(root)
    assert {r for r in k.rules if r.startswith("FRAUD_INVEST_")} == {f"FRAUD_INVEST_0{n}" for n in range(1, 5)}
    assert {"PROHIBITED_GOODS_04", "PROHIBITED_GOODS_05"} <= set(k.rules)
    assert k.rules["PROHIBITED_GOODS_04"].source_refs == ["reklama_qonuni/modda_035"]
    assert "tronpick.io" in k.risky_domains and k.risky_domains["tronpick.io"]["verified"] == "false"
    assert all(row["source_url"].startswith("https://t.me/") for row in k.risky_domains.values())


def test_one_category_may_span_several_files_but_must_agree(tmp_path):
    root = tmp_path / "k"
    shutil.copytree(YADRO_ROOT / "knowledge", root)
    path = root / "rules" / "fraud_invest" / "sxema.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace(
        'title: "Shubhali investitsiya va mablag\' jalb qilish sxemalari"', 'title: "Boshqa nom"', 1), encoding="utf-8")
    errors = [p for p in check_knowledge(root) if p.level == "error"]
    assert any("defined differently" in str(p) for p in errors)


async def test_fraud_invest_with_ref_link_and_income_promise_is_high(real_app, door, mock_provider):
    seen = {}

    def legal(request):
        from yadro.llm.mock import material_text

        seen["text"] = material_text(request)
        return {"violations": [{"rule_id": "FRAUD_INVEST_03", "evidence_quote": "Referal havolam",
                                "evidence_source": "post_text", "explanation": "ogohlantirish yo'q",
                                "confidence": 0.8}], "no_violation_rules": []}

    mock_provider.handlers["legal"] = legal
    item_id = door.add_item(FRAUD_TEXT, entities=FRAUD_ENTITIES)
    out = await real_app.pipeline.analyze(door1.load_items([item_id], data_dir=door.root)[0], trigger="queue")
    with real_app.Session() as s:
        a = s.get(Analysis, out.analysis_id)
        _ = a.violations
    assert a.triage_tier == "full" and "entity:ref_link" in a.triage_reasons
    assert a.prefilter["flags"]["ref_link"] and a.prefilter["flags"]["income_promise"]
    assert a.prefilter["risky_domains"] == ["tronpick.io"]
    assert {"FRAUD_INVEST_01", "FRAUD_INVEST_03", "FRAUD_INVEST_04"} <= set(a.candidate_rules)
    assert a.violations[0].severity == "medium" and a.violations[0].verified_evidence
    assert a.risk_level == "high" and a.stages["scoring"]["boosted_to"] == "high"
    assert "xavfli domenlar ro'yxatida" in seen["text"] and "referal" in seen["text"]


async def test_no_boost_without_a_referral_link(real_app, door, mock_provider):
    mock_provider.handlers["legal"] = lambda r: {"violations": [{
        "rule_id": "FRAUD_INVEST_01", "evidence_quote": "oyiga 1000-2000$ daromat", "evidence_source": "post_text",
        "explanation": "x", "confidence": 0.5}], "no_violation_rules": []}
    item_id = door.add_item("Bu saytda oyiga 1000-2000$ daromat qilasiz!")
    out = await real_app.pipeline.analyze(door1.load_items([item_id], data_dir=door.root)[0], trigger="queue")
    with real_app.Session() as s:
        a = s.get(Analysis, out.analysis_id)
    assert a.risk_level == "medium" and "boosted_to" not in a.stages["scoring"]


async def test_bad_supplement_post_in_cyrillic_hits_article_35(real_app, door):
    text_ = "Ганодерма капсулалари саратон ва бепуштликни даволайди! Буюртма: +998 90 123 45 67"
    k = real_app.knowledge
    item = door1.load_items([door.add_item(text_, language_hint="uz-cyrl")], data_dir=door.root)[0]
    t = triage(item, k, control_pct=0)
    assert t.tier == "full" and "rule:PROHIBITED_GOODS_04" in t.reasons


def test_precedents_match_identities_not_generic_text():
    p = Precedents.load(YADRO_ROOT / "knowledge")
    assert len(p.items) == 26 and len(p.active) == 25  # Texnomart stays inactive until its source is read
    hit = p.match(core_input("Aviabiletlar", entities=[{"type": "tg_username", "value": "@aviakassa721"}]))
    assert [(h["name"], h["matched_on"], h["method"]) for h in hit] == [("Aviakassa721", "username", "exact")]
    assert p.match(core_input("Yangi e'lon", username="umra_rasmiy_uz", title="Umra Rasmiy"))[0]["name"] == \
        "Umra rasmiy"
    assert p.match(core_input("Qo'qimboyliklar kanaliga obuna bo'ling", username="x",
                              entities=[{"type": "tg_username", "value": "@qoqimboyliklar"}]))[0]["name"] == \
        "Qo’qimboyliklar"
    company = p.match(core_input("Sharofiddin Travel bilan umra safari!"))
    assert company[0]["name"] == "Sharofiddin Travel" and company[0]["matched_on"] == "text"
    assert p.match(core_input("Umra ziyorati uchun ro'yxat ochildi")) == []
    assert p.match(core_input("Texnomart do'konlarida chegirma")) == []


def test_precedent_hit_sends_the_item_to_full(real_app):
    item = core_input("Aviabiletlar arzon", entities=[{"type": "tg_username", "value": "@aviakassa721"}])
    hits = real_app.pipeline.precedents.match(item)
    t = triage(item, real_app.knowledge, hits, control_pct=0)
    assert t.tier == "full" and "precedent:Aviakassa721" in t.reasons and t.precedent_hits == hits


def test_scope_of_landing_pages_and_posts():
    aviator = parse_landing((FUNNEL / "l_aviator_signal.html").read_text(encoding="utf-8"), "aviator_signal")
    assert assess([], title=aviator["title"], description=aviator["description"]).scope == "out_of_scope"
    assert assess(["Toshkentda yangi do'kon ochildi, narxlar 50 000 so'mdan"]).scope == "uz"
    assert assess(["В Ташкенте открылся новый магазин, цены от 50 000 сум"], phones=["+998901234567"]).scope == "uz"
    assert assess(["Win big today!", "Call +91 98765 43210, deposit in ₹"], phones=["+919876543210"]).scope == \
        "out_of_scope"
    assert assess([""]).scope == "unknown"


async def test_scope_is_stored_and_copied_to_analyses(app, door, settings):
    foreign = door.add_source("aviator_signal", "gambling", "AVIATOR VIP SIGNAL")
    door.add_item("Signals active 2:00 PM (India time). Deposit ₹500 now", source_id=foreign)
    door.add_item("Toshkentda yangi bog' ochildi")
    q = app.queue()
    rows = {src["username"]: res.scope for src, res in compute_all(app.Session, q.reader, q.kw)}
    assert rows == {"testkanal": "uz", "aviator_signal": "out_of_scope"}
    with app.Session() as s:
        assert {r.username: r.scope for r in s.scalars(select(SourceScope))} == rows
    item_id = door.add_item("Win now! Deposit ₹500", source_id=foreign)
    out = await app.pipeline.analyze(door1.load_items([item_id], data_dir=door.root)[0], trigger="manual")
    with app.Session() as s:
        assert s.get(Analysis, out.analysis_id).scope == "out_of_scope"
