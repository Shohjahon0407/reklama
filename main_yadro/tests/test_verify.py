import pytest

from yadro.config import VerifySettings
from yadro.material import ChunkData
from yadro.verify import verify_quote

CFG = VerifySettings()

POST = ChunkData("post_text", "post_text",
                 "🔥 Faqat bugun! Smartfonlar 0% ga NASIYA, 12 oyga.\nBatafsil: @shop_uz\nNarxi: 2 500 000 so‘m")
IMG = ChunkData("image:aaaaaaaaaaaa", "image", "КРЕДИТ БЕЗ СПРАВОК\nдо 50 000 000 сум",
                visual_description="Bank logotipi va kredit karta tasviri")
RU = ChunkData("post_meta", "post_meta", "Tugma: Ставки на спорт -> https://melbet.example")
CHUNKS = [POST, IMG, RU]


def check(quote, source="post_text"):
    return verify_quote(quote, source, CHUNKS, CFG)


def test_exact_with_case_spaces_and_punctuation():
    r = check("smartfonlar 0% ga nasiya,   12 oyga")
    assert r.verified and r.method == "exact" and r.matched_source == "post_text"
    assert r.matched_text.startswith("Smartfonlar 0% ga NASIYA")


def test_apostrophe_and_digit_groups():
    assert check("Narxi: 2500000 so'm").verified


def test_cyrillic_quote_against_cyrillic_text_and_latin_transcription():
    assert check("Кредит без справок", "image:aaaaaaaaaaaa").verified
    r = check("kredit bez spravok", "image:aaaaaaaaaaaa")
    assert r.verified and r.matched_source == "image:aaaaaaaaaaaa"


def test_wrong_source_is_corrected():
    r = check("КРЕДИТ БЕЗ СПРАВОК", "post_text")
    assert r.verified and r.matched_source == "image:aaaaaaaaaaaa"


def test_fuzzy_small_typo():
    r = check("Smartfonlar 0% ga nasiya, 12 oyga!!", "post_text")
    assert r.verified
    r = check("Smartfonlar 0% qa nasiya 12 oyga", "post_text")  # one letter wrong
    assert r.verified and r.method == "fuzzy" and r.score >= 90


def test_ellipsis_parts_must_be_in_same_chunk():
    assert check("Faqat bugun! … 12 oyga").verified
    assert not check("Faqat bugun! … КРЕДИТ БЕЗ СПРАВОК").verified


def test_short_part_needs_exact():
    assert check("0%").verified is False  # too short to verify on its own
    assert check("0% ga").verified


def test_absent_and_invented():
    r = check("Daromad kafolatlangan, 30% oyiga")
    assert not r.verified and r.method == "none"


def test_visual_description_is_flagged():
    r = check("Bank logotipi va kredit karta", "image:aaaaaaaaaaaa")
    assert r.verified and r.method == "visual"


@pytest.mark.parametrize("quote", ["", "   ", "…"])
def test_empty(quote):
    assert not check(quote).verified
