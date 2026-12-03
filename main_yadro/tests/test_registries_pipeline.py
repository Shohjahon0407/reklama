"""Registry checks inside the pipeline (mock provider): the umra acceptance case and its neighbours.

Acceptance (YADRO v3, 2.3/2.4): an umra ad whose phone and name are not in the official list gives
registry_checks result no_match with needs_review, the analysis is at least high and needs review, and
no violation is confirmed."""

import json
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select

from main_yadro.readers import door1
from yadro.app import App
from yadro.db.models import Analysis
from yadro.llm.mock import default_classify
from yadro.registries import sources as S
from yadro.registries.store import write_registry
from tier_helpers import all_sources_high  # noqa: F401 (fixture)

# These tests predate channel tiers: every test source is high (analysed in full).
pytestmark = pytest.mark.usefixtures("all_sources_high")

FX = Path(__file__).parent / "fixtures" / "registries"
FETCHED_AT = "2026-12-02T08:00:00+00:00"
UMRA_RULES = {
    "category": {"code": "LICENSE_REGISTRY", "title": "Litsenziya va reyestr",
                 "description_for_model": "services that need a licence"},
    "rules": [{"id": "LICENSE_REGISTRY_03", "title": "Umra xizmati litsenziyasi tasdiqlanmagan",
               "source_refs": ["reklama_qonuni/modda_016"], "question": "Umra litsenziyasi reyestrda bormi?",
               "severity": "medium", "uses_registry": True, "signals": [r"\b(umra|umrah|hajj?)\b"],
               "always_check_in": ["LICENSE_REGISTRY"], "fine_ref": "reklama_qonuni/modda_047"}],
}
AD = "Umra ziyorati 2027! Makka va Madina, 14 kun, narxi 18 mln so'm. Joylar cheklangan. Tel: +998 90 123 45 67"


def write_umra(knowledge: Path) -> dict:
    rows, updated = S.parse_umra((FX / "umra_oz.html").read_text(encoding="utf-8"))
    _, meta = write_registry(knowledge, "umra_operators", rows, {
        "title": "Umra litsenziyasiga ega subyektlar", "source_url": S.UMRA_URL, "source_page": S.UMRA_URL,
        "fetched_at": FETCHED_AT, "publisher": "gov.uz (Din ishlari bo'yicha qo'mita)", "services": ["umra"],
        "as_of": updated})
    return meta


@pytest.fixture
def umra_app(settings, mock_provider, mock_stt):
    """The test knowledge plus a LICENSE_REGISTRY umra rule and the umra list parsed from the saved page."""
    (settings.knowledge_dir / "rules" / "LICENSE_REGISTRY.yaml").write_text(
        yaml.safe_dump(UMRA_RULES, allow_unicode=True, sort_keys=False))
    a = App(settings, provider="mock", allow_mock=True, stt_chain=[mock_stt])
    a._provider = mock_provider
    yield a
    a.close()


async def analyze(app, door, text: str, phone: str | None = "+998901234567"):
    entities = [{"type": "phone", "value": phone, "raw": phone}] if phone else []
    item_id = door.add_item(text, entities=entities)
    item = door1.load_items([item_id], data_dir=door.root)[0]
    await app.pipeline.analyze(item, trigger="manual")
    with app.Session() as s:
        a = s.scalars(select(Analysis).order_by(Analysis.id.desc())).first()
        _ = (a.violations, a.registry_checks)
        return a


def legal_prompt(mock_provider) -> str:
    return "\n".join(p.text for p in mock_provider.calls_for("legal")[-1].parts if hasattr(p, "text"))


def no_forbidden_wording(a: Analysis) -> None:
    texts = [a.summary_uz or "", json.dumps(a.review_reasons or [], ensure_ascii=False)]
    texts += [v.explanation or "" for v in a.violations]
    texts += [json.dumps(c.match_details or {}, ensure_ascii=False) for c in a.registry_checks]
    assert "litsenziyasiz" not in " ".join(texts).lower()


async def test_umra_ad_not_in_the_list_needs_review_and_is_never_confirmed(umra_app, settings, door, mock_provider):
    meta = write_umra(settings.knowledge_dir)
    a = await analyze(umra_app, door, AD)
    assert mock_provider.handlers["classify"] is default_classify  # the mock's own classify says "umra"
    assert a.advertiser == {"name": None, "type": "unknown", "license_claimed": False, "license_text": None,
                            "service": "umra"}
    [c] = a.registry_checks
    assert (c.registry_name, c.service, c.result, c.needs_review, c.matched) == ("umra_operators", "umra", "no_match",
                                                                                 True, False)
    assert (c.key_type, c.confidence, c.entity_type, c.entity_value) == (None, None, "phone", "+998901234567")
    assert (c.registry_fetched_at, c.registry_sha256) == (FETCHED_AT, meta["sha256"])
    assert c.match_details["keys_tried"] == ["phone"] and c.match_details["source_url"] == S.UMRA_URL

    assert a.risk_level == "high" and a.needs_review is True
    assert a.review_reasons == ["umra: rasmiy ro'yxatda topilmadi"]
    assert "umra: rasmiy ro'yxatda topilmadi" in a.stages["scoring"]["reason"]
    assert a.stages["registry"]["results"] == {"umra_operators": "no_match"}
    [v] = a.violations
    assert v.rule_id == "LICENSE_REGISTRY_03" and v.verified_evidence is True
    assert v.needs_review is True and v.confirmed is False and v.confidence <= 0.5
    assert v.registry_check_ids == [c.id]

    facts = legal_prompt(mock_provider)
    assert ("Reyestr tekshiruvi (umra_operators, gov.uz (Din ishlari bo'yicha qo'mita), 2026-12-02 holatiga): "
            "reklama beruvchi rasmiy ro'yxatda topilmadi (tekshirilgan kalitlar: telefon)") in facts
    assert "Bu litsenziya yo'qligini anglatmaydi" in facts and "litsenziyasiz" not in facts.lower()
    assert "Reyestr: umra: rasmiy ro'yxatda topilmadi. Inspektor ko'rib chiqishi kerak." in a.summary_uz
    no_forbidden_wording(a)


async def test_umra_name_and_phone_not_found_even_without_a_violation(umra_app, settings, door, mock_provider):
    write_umra(settings.knowledge_dir)
    mock_provider.handlers["classify"] = lambda r: {**default_classify(r), "advertiser_name": "Barakat Safar Travel",
                                                    "advertiser_type": "company"}
    mock_provider.handlers["legal"] = lambda r: {"violations": [], "no_violation_rules": ["LICENSE_REGISTRY_03"]}
    a = await analyze(umra_app, door, AD)
    [c] = a.registry_checks
    assert (c.result, c.needs_review, c.entity_type, c.entity_value) == ("no_match", True, "company_name",
                                                                         "Barakat Safar Travel")
    assert c.match_details["keys_tried"] == ["phone", "name"]
    assert a.violations == [] and a.risk_level == "high" and a.needs_review is True
    assert a.stages["scoring"]["base_level"] == "none" and a.stages["scoring"]["boosted_to"] == "high"
    no_forbidden_wording(a)


async def test_umra_operator_found_by_a_branch_phone(umra_app, settings, door, mock_provider):
    write_umra(settings.knowledge_dir)
    a = await analyze(umra_app, door, AD.replace("+998 90 123 45 67", "+998 77 446 87 88"), phone="+998774468788")
    [c] = a.registry_checks
    assert (c.result, c.key_type, c.match_method, c.confidence, c.needs_review, c.matched) == (
        "match", "phone", "branch", 0.9, False, True)
    assert c.matched_row["name_raw"] == "“Hikmat Umra Travel” MChJ" and c.entity_value == "+998774468788"
    assert a.review_reasons is None and "umra" not in (a.stages["scoring"].get("reason") or "")
    [v] = a.violations  # the mock legal model flags it anyway; the registry left nothing open
    assert v.needs_review is False and v.confirmed is True
    assert "rasmiy ro'yxatda topildi (umra_operators)" in a.summary_uz


async def test_umra_list_not_fetched_means_not_checked(umra_app, door, mock_provider):
    a = await analyze(umra_app, door, AD)
    [c] = a.registry_checks
    assert (c.result, c.needs_review, c.match_details["reason"]) == ("not_applicable", True, "registry_unavailable")
    assert a.needs_review is True and a.review_reasons == ["umra: reyestr mavjud emas, tekshirilmadi (umra_operators)"]
    assert "umra" not in (a.stages["scoring"].get("reason") or "")  # nothing was compared: no umra signal
    assert all(v.confirmed is False for v in a.violations)


async def test_news_about_umra_is_not_checked(umra_app, settings, door, mock_provider):
    write_umra(settings.knowledge_dir)
    mock_provider.handlers["classify"] = lambda r: {"is_ad": False, "ad_confidence": 0.1, "categories": [],
                                                    "advertiser_name": None, "service_requires_license": "umra",
                                                    "reason": "yangilik"}
    a = await analyze(umra_app, door, "Din ishlari qo'mitasi umra mavsumi haqida ma'lumot berdi.", phone=None)
    assert a.registry_checks == [] and a.advertiser["service"] == "none"
    assert a.stages["registry"]["status"] == "skipped" and a.needs_review is False


async def test_model_wording_is_scrubbed(umra_app, settings, door, mock_provider):
    write_umra(settings.knowledge_dir)
    mock_provider.handlers["legal"] = lambda r: {"violations": [{
        "rule_id": "LICENSE_REGISTRY_03", "evidence_quote": "Umra ziyorati 2027!", "evidence_source": "post_text",
        "explanation": "Operator litsenziyasiz faoliyat yuritmoqda.", "confidence": 0.9}], "no_violation_rules": []}
    mock_provider.handlers["summary"] = lambda r: {"summary_uz": "Litsenziyasiz umra xizmati reklamasi."}
    a = await analyze(umra_app, door, AD)
    [v] = a.violations
    assert v.explanation == "Operator litsenziyasi rasmiy ro'yxatda topilmagan faoliyat yuritmoqda."
    assert v.confirmed is False and v.confidence == 0.5  # a phone/name miss is weak evidence
    no_forbidden_wording(a)
