from datetime import datetime, timezone

import pytest

from parser.parse import parse_channel_page, parse_landing_page
from parser.textutil import language_hint, parse_count, parse_duration
from tests.conftest import load_fixture


def page(name):
    return parse_channel_page(load_fixture(name))


def post(pg, post_id):
    return next(p for p in pg.posts if p.post_id == post_id)


def test_channel_info_and_pagination():
    pg = page("s_kunuz.html")
    assert pg.channel.username == "kunuz"
    assert pg.channel.title == "Kun.uz | Rasmiy kanal"
    assert pg.channel.subscribers_raw == "71.2K"
    assert pg.channel.subscribers == 71200
    assert len(pg.posts) == 20
    assert pg.before == 101740 == pg.min_id


def test_empty_page_ends_pagination():
    pg = page("s_kunuz_before_1.html")
    assert pg.posts == []
    assert pg.before is None


def test_basic_post_fields():
    p = post(page("s_kunuz.html"), 101758)
    assert p.external_ref == "kunuz/101758"
    assert p.url == "https://t.me/kunuz/101758"
    assert p.posted_at == datetime(2026, 12, 1, 11, 15, 42, tzinfo=timezone.utc)
    assert p.views_raw.endswith("K") and p.views > 1000
    assert p.text.startswith("Saida Mirziyoyeva Putin bilan uçraşadi\n\nRossiya prezidenti")
    assert "<br" in p.text_html and "<" not in p.text
    assert "👉 https://kun.uz/uz/44611951" in p.text  # emoji kept from <i class="emoji"><b>
    assert p.block_html.startswith("<div class=\"tgme_widget_message")


def test_big_video_keeps_thumbnail():
    p = post(page("s_kunuz.html"), 101758)
    video, thumb = p.media
    assert video.type == "video" and video.url is None
    assert video.unavailable_reason == "Media is too big"
    assert video.duration_sec == 369
    assert (video.width, video.height) == (1280, 720)
    assert thumb.kind == "video_thumb" and thumb.type == "image"
    assert thumb.url.startswith("https://cdn")


def test_small_video_has_src_and_cover():
    p = post(page("s_uzumbank.html"), 1637)
    video, cover = p.media
    assert video.type == "video"
    assert video.url.startswith("https://cdn") and ".mp4" in video.url
    assert cover.kind == "video_thumb" and cover.url.startswith("https://cdn")


def test_round_video():
    p = post(page("s_mohirdev.html"), 3252)
    assert p.media[0].kind == "round_video"
    assert p.media[0].url and p.media[0].duration_sec == 34


def test_grouped_album_ids():
    pg = page("s_spotuz.html")
    p = post(pg, 41412)
    assert p.group_ids == [41412, 41413, 41414, 41415, 41416, 41417]
    assert p.max_id == 41417
    assert [m.position for m in p.media] == list(range(6))
    assert all(m.type == "image" and m.url for m in p.media)


def test_inline_buttons():
    p = post(page("s_daryo.html"), 139745)
    assert p.buttons == [
        {"text": "HOZIROQ TOMOSHA QILING 🎥", "url": "https://youtu.be/Xc1yGzZ-DtY?si=B5fxaE8_Zr3lQvOC"}
    ]


def test_channel_username_is_lowercased_but_raw_kept():
    p = page("s_daryo.html").posts[0]
    assert p.channel == "daryo"
    assert p.data_post.startswith("Daryo/")


def test_forwarded_with_and_without_link():
    p = post(page("s_korzinkauz.html"), 28837)
    assert p.forwarded_from == "Korzinka Biznes"
    assert p.forwarded_from_url == "https://t.me/korzinkabiz/1846"
    p = post(page("s_uzreport.html"), 69821)
    assert p.forwarded_from == "UZREPORT SPORT | RASMIY"
    assert p.forwarded_from_url is None


def test_signature_edited_link_preview():
    pg = page("s_durov.html")
    p = post(pg, 558)
    assert p.author_signature == "Pavel Durov"
    assert p.tg_edited is True
    assert post(pg, 559).tg_edited is False
    p = post(pg, 573)
    assert p.link_preview["url"] == "https://fragment.com/username/liar"
    assert p.link_preview["title"] == "Buy @liar"
    assert p.media[-1].kind == "link_preview_image"


def test_reply_text_is_not_post_text():
    p = post(page("s_durov.html"), 558)
    assert p.reply_to["url"] == "https://t.me/durov/557"
    assert p.text.startswith("CORRECTION:")
    assert "CEOs who aren" not in p.text
    assert "CEOs who aren" in p.reply_to["text"]


def test_poll():
    p = post(page("s_pythonuz.html"), 625)
    assert p.text == ""
    assert p.poll["question"].startswith("Python dasturlash tili")
    assert len(p.poll["options"]) == 4


def test_fallback_labels_are_not_unsupported_content():
    assert post(page("s_durov.html"), 559).unsupported == []
    p = post(page("s_uzumbank.html"), 1634)
    assert p.text == "" and p.media == []
    assert p.unsupported == ["Please open Telegram to view this post"]


def test_landing_page_classification():
    info = parse_landing_page(load_fixture("info_kunuz.html"))
    assert info.kind == "channel" and info.subscribers > 70000
    assert parse_landing_page(load_fixture("info_paymeuz.html")).kind == "missing"


@pytest.mark.parametrize(
    "raw,expected",
    [("3.74K", 3740), ("2.4M", 2400000), ("540K", 540000), ("71 151 subscribers", 71151),
     ("1,234", 1234), ("71 151 members", 71151), ("52", 52), ("", None), (None, None)],
)
def test_parse_count(raw, expected):
    assert parse_count(raw) == expected


def test_parse_duration():
    assert parse_duration("6:09") == 369
    assert parse_duration("1:02:03") == 3723
    assert parse_duration("x") is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Toshkentda yangi loyihalar boshlandi, ko‘proq ma’lumot saytda", "uz-latn"),
        ("Тошкентда янги лойиҳалар бошланди, кўпроқ маълумот", "uz-cyrl"),
        ("В Узбекистане предлагают ввести обязательное страхование", "ru"),
        ("Uzum Market акция: chegirmalar 50% gacha, скидки до 50% на всё", "mixed"),
        ("ok", None),
    ],
)
def test_language_hint(text, expected):
    assert language_hint(text) == expected


def test_sticker_uses_data_webp_not_inline_placeholder():
    p = post(page("s_uzum_market_before_2850.html"), 2845)
    (sticker,) = p.media
    assert sticker.kind == "sticker" and sticker.type == "image"
    assert sticker.url.startswith("https://cdn") and not sticker.url.startswith("data:")


def test_no_data_uri_is_ever_a_media_url():
    for name in ("s_uzum_market_before_2850.html", "s_kunuz.html", "s_durov.html", "s_mohirdev.html"):
        for p in page(name).posts:
            assert all(not (m.url or "").startswith(("data:", "/")) for m in p.media)
