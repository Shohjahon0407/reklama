import pytest
from sqlalchemy import delete, select

from db.models import Entity, Item, Media
from parser.channels import ChannelCfg
from parser.entities import affiliate_id, extract_entities, extract_from_text, forward_source
from parser.parse import parse_channel_page
from tests.conftest import load_fixture


def page_entities(name):
    out = []
    for p in parse_channel_page(load_fixture(name)).posts:
        out.extend((p.post_id, e) for e in extract_entities(p))
    return out


def values(entities, type_):
    return sorted({e.value for _, e in entities if e.type == type_})


def test_forward_source_from_live_page():
    ents = page_entities("s_algotredinguzb.html")
    assert values(ents, "forward_source") == ["PICKSAYTPULISHLASH"]
    fwd = next(e for _, e in ents if e.type == "forward_source")
    assert fwd.raw == "TRONPICK UZB"


@pytest.mark.parametrize("url,name,expected", [
    ("https://t.me/PICKSAYTPULISHLASH/5007", "TRONPICK UZB", "PICKSAYTPULISHLASH"),
    (None, "UZREPORT SPORT | RASMIY", "UZREPORT SPORT | RASMIY"),
    ("https://t.me/c/1234567/89", "Yopiq kanal", "Yopiq kanal"),
    (None, None, None),
])
def test_forward_source_rules(url, name, expected):
    assert forward_source(url, name) == expected


def test_ref_links_and_affiliate_ids():
    ents = page_entities("s_algotredinguzb.html")
    assert "https://app.lbxinfo.org/goto/raf2?rid=8289781" in values(ents, "ref_link")
    assert {"bchpick:feruz77", "lbxinfo:8289781"} <= set(values(ents, "affiliate_id"))


def test_rotating_refpa_domains_merge_into_one_affiliate_id():
    nov = page_entities("s_uzb_tekin_kupon_nov.html")
    apr = page_entities("s_uzb_tekin_kupon_apr.html")
    domains = {v.split("/")[2] for v in values(nov, "ref_link") + values(apr, "ref_link")}
    assert {"refpa-78460.com", "refpa27918.com"} <= domains
    assert values(nov, "affiliate_id") == values(apr, "affiliate_id") == ["refpa:s_1342963"]
    # the double-escaped "&amp;amp;" in Telegram's href is undone
    assert all("amp;" not in v for v in values(nov, "ref_link"))


@pytest.mark.parametrize("host,params,expected", [
    ("refpa749456.pro", {"tag": "s_1342963m_355c_"}, "refpa:s_1342963"),
    ("refpa-78460.com", {"tag": "s_1342963m_355c_", "site": "1342963"}, "refpa:s_1342963"),
    ("bitpick.io", {"ref": "Feruz77"}, "bitpick:feruz77"),
    ("app.lbxinfo.org", {"rid": "8289781"}, "lbxinfo:8289781"),
    ("shop.uz", {"utm_source": "tg"}, None),
])
def test_affiliate_id(host, params, expected):
    assert affiliate_id(host, params) == expected


def test_promo_codes_and_file_names():
    ents = page_entities("s_uzb_tekin_kupon_nov.html")
    promos = values(ents, "promo_code")
    assert "KUPON100" in promos and len(promos) > 5
    assert values(ents, "file_name") == ["KUPON100. .apk"]
    raw = next(e.raw for _, e in ents if e.type == "file_name")
    assert raw == "KUPON100.   .apk"


@pytest.mark.parametrize("text,codes", [
    ("🎁 Pramokod: KUPON100", ["KUPON100"]),
    ("📝Kupon kodi. NFNVV", ["NFNVV"]),
    ("Промокод ADAD на бонус", ["ADAD"]),
    ("promo code: bonus2026", ["BONUS2026"]),
    ("Promokod bilan chegirma oling", []),
    ("Tasdiqlash kod: 4821", ["4821"]),
])
def test_promo_code_patterns(text, codes):
    assert [e.value for e in extract_from_text(text) if e.type == "promo_code"] == codes


async def test_reparse_entities_adds_new_types_idempotently(env):
    env.tg.page("/s/algotredinguzb", load_fixture("s_algotredinguzb.html"))
    env.tg.page("/s/algotredinguzb?before=11291", load_fixture("s_kunuz_before_1.html"))
    env.tg.page("/s/uzb_tekin_kupon", load_fixture("s_uzb_tekin_kupon_nov.html"))
    env.tg.page("/s/uzb_tekin_kupon?before=29784", load_fixture("s_kunuz_before_1.html"))
    env.store.sync_sources([ChannelCfg("algotredinguzb", tier="high"),
                            ChannelCfg("uzb_tekin_kupon", tier="high")])
    await env.runner.run_cycle("run-once")
    with env.store.Session.begin() as s:  # simulate posts stored before the new entity types existed
        s.execute(delete(Entity).where(Entity.type.in_(["forward_source", "ref_link", "affiliate_id",
                                                        "promo_code", "file_name"])))
        for m in s.scalars(select(Media).where(Media.type == "document")):
            m.status, m.meta = "unavailable", {"kind": "document"}

    first = env.store.reparse_entities()
    second = env.store.reparse_entities()
    assert first == second and first["forward_source"] > 0 and first["affiliate_id"] > 0
    with env.store.Session() as s:
        fwd = s.scalars(select(Entity.value).join(Item).where(Entity.type == "forward_source")).all()
        affs = set(s.scalars(select(Entity.value).where(Entity.type == "affiliate_id")))
        docs = s.scalars(select(Media).where(Media.type == "document")).all()
    assert set(fwd) == {"PICKSAYTPULISHLASH"}
    assert "refpa:s_1342963" in affs
    assert docs and all(d.status == "skipped_unsafe" and d.meta["file_name"] for d in docs)
    only = env.store.reparse_entities(channel="algotredinguzb")
    assert only["items"] == 20
