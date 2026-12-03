from yadro.knowledge import load_knowledge
from yadro.material import ChunkData
from yadro.prefilter import features, select_rules
from yadro_testkit import write_knowledge


def k(tmp_path):
    return load_knowledge(write_knowledge(tmp_path / "k"))


def post(text, *more):
    return [ChunkData("post_text", "post_text", text), *more]


def test_foreign_currency_and_marker(tmp_path):
    f = features(post("Kia Sportage. Narxi 25 000 $ dan.\nBuyurtma: @kia_uz\n\nReklama"), k(tmp_path))
    assert f.flags["foreign_currency"] and f.ad_marker == "reklama"
    assert "LANGUAGE_CURRENCY_01" not in f.signal_hits  # triggered by the feature, not a regex
    f = features(post("Ташкент: курс доллара вырос до 12 700 сум"), k(tmp_path))
    assert f.flags["foreign_currency"] and f.ad_marker is None


def test_marker_variants(tmp_path):
    for tail in ("Реклама", "#reklama", "*Reklama", "Ta’lim granti doirasida ijtimoiy reklama"):
        assert features(post(f"Matn...\n{tail}"), k(tmp_path)).ad_marker is not None
    assert features(post("Reklama bozori o'sdi, deydi mutaxassislar.\nBatafsil saytda"), k(tmp_path)).ad_marker is None


def test_signals_on_canonical_text_of_any_chunk(tmp_path):
    img = ChunkData("image:abcabcabcabc", "image", "MELBET — PROMOKOD: BONUS100")
    f = features(post("Sport yangiliklari", img), k(tmp_path))
    assert f.signal_hits["GAMBLING_01"] == ["image:abcabcabcabc: melbet"]
    assert "GAMBLING_01" in f.strong_hits


def test_select_rules_gating(tmp_path):
    kn = k(tmp_path)
    f = features(post("Smartfonlar 0% ga nasiya!"), kn)
    sel = select_rules(f, kn, True, 0.9, ["FINANCE"], 0.5)
    assert sel.run_legal and "FINANCE_01" in sel.candidates
    # same text, classifier says news: no legal check without marker or strong signal
    sel = select_rules(f, kn, False, 0.1, [], 0.5)
    assert sel.candidates and not sel.run_legal
    # an ad without any signal still gets its category's always_check_in rules
    f = features(post("Yangi kredit karta, ariza qoldiring"), kn)
    sel = select_rules(f, kn, True, 0.8, ["FINANCE"], 0.5)
    assert sel.candidates == ["FINANCE_01"] and sel.run_legal
    # strong signal overrides a not-an-ad classification (prompt injection / classifier miss)
    f = features(post("1XBET promokod: SUPER777, 200% bonus"), kn)
    sel = select_rules(f, kn, False, 0.2, [], 0.5)
    assert sel.run_legal and sel.reason.startswith("strong signal")


def test_marker_styles_seen_in_real_channels(tmp_path):
    kn = k(tmp_path)
    gazeta = "...выгода при покупке — до 37 млн сумов (реклама).\nhttps://www.gazeta.uz/ru/2026/12/01/kia-sonet/"
    xushnudbek = "Batafsil UZCARD. Qulay yashang. Reklama"
    assert features(post(gazeta), kn).ad_marker == "reklama"
    assert features(post(xushnudbek), kn).ad_marker == "reklama"
    news = "Raqobat qo'mitasi 27 ta konsert reklamasida qonun buzilishini aniqladi.\nBatafsil: kun.uz"
    assert features(post(news), kn).ad_marker is None
