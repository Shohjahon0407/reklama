import pytest

from yadro.extract.text import canon, canon_text, language_stats, normalize, to_latin


@pytest.mark.parametrize("cyr,lat", [
    ("Ўзбекистон", "Oʻzbekiston"),
    ("Тошкентда ёшлар учун янги лойиҳа", "Toshkentda yoshlar uchun yangi loyiha"),
    ("ғалаба қилди", "gʻalaba qildi"),
    ("маъно", "maʼno"),
    ("подъезд", "podyezd"),
    ("центр цирк отец", "sentr sirk otets"),
    ("Еростат", "Yerostat"),
    ("юлдуз ЯНГИ", "yulduz YANGI"),
    ("ШАХАР Шахар", "SHAXAR Shaxar"),
    ("соль", "sol"),
])
def test_to_latin(cyr, lat):
    assert to_latin(cyr) == lat


@pytest.mark.parametrize("variants", [
    ["Oʻzbekiston", "O‘zbekiston", "O'zbekiston", "O`zbekiston", "Özbekiston", "Ўзбекистон", "OʻZBEKISTON"],
    ["gʻalaba", "g'alaba", "ğalaba", "ғалаба"],
    ["Toshkent", "Toşkent", "Тошкент"],
    ["uchrashadi", "uçraşadi", "учрашади"],
])
def test_canon_unifies_spellings(variants):
    assert len({canon_text(v) for v in variants}) == 1


def test_canon_details():
    assert canon_text("12 000 000 so‘m") == "12000000 som"
    assert canon_text("narxi 1.5 mln") == "narxi 1 5 mln"
    assert canon_text("İstanbul") == "istanbul"
    assert canon_text("  Bepul DOSTAVKA!!! ") == "bepul dostavka"
    assert canon_text("0% ga nasiya") == "0% ga nasiya"
    assert canon_text("$100 у.е.") == "$100 u ye"


def test_canon_index_maps_back_to_original():
    original = "Kredit: 0% ga NASIYA, 12 oyga!"
    c = canon(original)
    start = c.text.index("nasiya")
    s, e = c.span(start, start + len("nasiya"))
    assert original[s:e] == "NASIYA"
    cyr = "Тезкор кредит"
    c = canon(cyr)
    start = c.text.index("kredit")
    s, e = c.span(start, start + 6)
    assert cyr[s:e] == "кредит"


def test_normalize_strips_invisible():
    assert normalize("a​b‮c\r\nd") == "abc\nd"


@pytest.mark.parametrize("text,primary,state", [
    ("Toşkentda yangi loyihalar boşlandi va bu juda yaxşi", "uz-latn", True),
    ("Тошкентда янги лойиҳалар бошланди", "uz-cyrl", True),
    ("В Узбекистане предлагают ввести обязательное страхование", "ru", False),
    ("Best deals for your home, order now", "en", False),
])
def test_language_stats(text, primary, state):
    st = language_stats(text)
    assert st["primary"] == primary
    assert st["has_state_language"] is state


def test_language_stats_mixed_counts_uzbek_share():
    st = language_stats("Uzum Market акция chegirmalar 50% gacha скидки до 50% на всё")
    assert st["shares"]["uz-latn"] > 0.2 and st["has_state_language"]
    assert language_stats("")["primary"] is None
