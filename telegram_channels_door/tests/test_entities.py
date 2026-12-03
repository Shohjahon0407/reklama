import pytest

from parser.entities import extract_entities, extract_from_text, normalize_phone
from parser.parse import parse_channel_page
from tests.conftest import load_fixture


def of_type(items, type_):
    return [e.value for e in items if e.type == type_]


@pytest.mark.parametrize(
    "text",
    [
        "Murojaat uchun: +998 90 123 45 67",
        "Tel: +998901234567",
        "tel 998 90 123-45-67 ga qo'ng'iroq qiling",
        "Qo'ng'iroq: 90-123-45-67",
        "Aloqa (90) 1234567 orqali",
        "Aloqa (90)123-45-67",
        "90 123 45 67 raqamiga yozing",
        "Buyurtma: 901234567",
        "+998 (90) 123 45 67",
    ],
)
def test_uz_phone_formats(text):
    assert of_type(extract_from_text(text), "phone") == ["+998901234567"]


def test_landline_and_multiple_phones():
    items = extract_from_text("Ofis: 71 200 00 00, mobil: 93-555-66-77 / 97 111 22 33")
    assert of_type(items, "phone") == ["+998712000000", "+998935556677", "+998971112233"]


def test_not_phones():
    items = extract_from_text(
        "Karta: 8600 1234 5678 9012. Narxi 150 000 000 so'm. Sana 01.12.2026. Kod 12 345 67 89"
    )
    assert of_type(items, "phone") == []


def test_normalize_phone():
    assert normalize_phone("+998 (33) 123-45-67") == "+998331234567"
    assert normalize_phone("12 345 67 89") is None
    assert normalize_phone("+998 12 345 67 89") == "+998123456789"  # explicit country code is kept


def test_phone_context():
    text = "Batafsil ma'lumot uchun qo'ng'iroq qiling: +998 90 123 45 67. Manzil: Toshkent"
    (e,) = [e for e in extract_from_text(text) if e.type == "phone"]
    assert e.raw == "+998 90 123 45 67"
    assert "qo'ng'iroq qiling" in e.context and "Manzil" in e.context


def test_telegram_links_and_usernames():
    items = extract_from_text(
        "Kanalimiz: t.me/Uzum_Market, bot: https://t.me/uzumbank_bot?start=ad1 "
        "va @Korzinka_Uz. Guruh: https://t.me/+AbCdEf123 email: info@uzum.uz"
    )
    assert set(of_type(items, "tg_link")) == {
        "https://t.me/Uzum_Market",
        "https://t.me/uzumbank_bot?start=ad1",
        "https://t.me/+AbCdEf123",
    }
    assert set(of_type(items, "tg_username")) == {"@uzum_market", "@uzumbank_bot", "@korzinka_uz"}
    assert of_type(items, "email") == ["info@uzum.uz"]
    assert of_type(items, "domain") == []  # telegram links and email domains are not domains


def test_urls_and_domains():
    items = extract_from_text(
        "Saytimiz: https://WWW.Uzum.uz/ru/promo?utm=tg. Batafsil: kun.uz/news/123 yoki www.olx.uz."
    )
    assert of_type(items, "url") == [
        "https://www.uzum.uz/ru/promo?utm=tg",
        "https://www.olx.uz",
        "https://kun.uz/news/123",
    ]
    assert of_type(items, "domain") == ["uzum.uz", "olx.uz", "kun.uz"]


def test_hashtags_emails_not_usernames():
    items = extract_from_text("#aksiya #Chegirma_2026 #1 yozing: sales@mediapark.uz")
    assert of_type(items, "hashtag") == ["#aksiya", "#chegirma_2026"]
    assert of_type(items, "tg_username") == []


def test_stir_and_license():
    items = extract_from_text(
        "MChJ «Savdo» STIR: 301234567. Markaziy bank litsenziyasi №25. Лицензия № АА 0012345"
    )
    assert of_type(items, "stir") == ["301234567"]
    assert of_type(items, "license_no") == ["25", "АА0012345"]
    assert of_type(items, "phone") == []


def test_unformatted_nine_digits():
    items = extract_from_text("Kod 412345678 va narx 300000000 so'm")
    assert of_type(items, "stir") == ["412345678"]


def test_post_entities_from_fixture_buttons_and_hidden_links():
    pg = parse_channel_page(load_fixture("s_daryo.html"))
    p = next(p for p in pg.posts if p.post_id == 139745)
    items = extract_entities(p)
    assert of_type(items, "button_url") == ["https://youtu.be/Xc1yGzZ-DtY?si=B5fxaE8_Zr3lQvOC"]
    button = next(e for e in items if e.type == "button_url")
    assert button.raw.startswith("HOZIROQ TOMOSHA QILING")
    assert "youtu.be" in of_type(items, "domain")

    kun = parse_channel_page(load_fixture("s_kunuz.html"))
    p = next(p for p in kun.posts if p.post_id == 101758)
    items = extract_entities(p)
    # "Kun.uz rasmiy kanali" is a hidden link to t.me/kunuz
    link = next(e for e in items if e.type == "tg_link" and e.value == "https://t.me/kunuz")
    assert link.raw == "Kun.uz rasmiy kanali"
    assert "@kunuz" in of_type(items, "tg_username")
    assert "https://kun.uz/uz/44611951" in of_type(items, "url")


def test_post_entities_forward_and_link_preview():
    p = next(p for p in parse_channel_page(load_fixture("s_korzinkauz.html")).posts if p.post_id == 28837)
    items = extract_entities(p)
    assert "https://t.me/korzinkabiz/1846" in of_type(items, "tg_link")
    assert "@korzinkabiz" in of_type(items, "tg_username")

    p = next(p for p in parse_channel_page(load_fixture("s_durov.html")).posts if p.post_id == 573)
    items = extract_entities(p)
    assert "https://fragment.com/username/liar" in of_type(items, "url")
    assert "fragment.com" in of_type(items, "domain")


def test_bare_domain_is_a_domain_not_a_link():
    items = extract_from_text("Batafsil: wuling-uzbekistan.uz yoki https://Wuling-Uzbekistan.uz/")
    assert of_type(items, "url") == ["https://wuling-uzbekistan.uz"]
    assert of_type(items, "domain") == ["wuling-uzbekistan.uz"]
