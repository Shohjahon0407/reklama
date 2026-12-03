"""Every page answers 200 and shows its main data, with and without core.db."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from builder import ITEM_AD, ITEM_ERROR, ITEM_VIDEO, ITEM_XSS, KNOWLEDGE_SRC
from panel.app import create_app
from panel.data.knowledge import source_files

SOURCES = len(source_files(KNOWLEDGE_SRC))  # the real knowledge base grows; count it, don't pin it

PAGES = {
    "/": ["Televideniyadagi qonun buzilgan reklamalar", "Ijtimoiy tarmoqlardagi qonun buzilgan reklamalar",
          'href="/tv?view=confirmed#roliklar"', 'href="/findings?tab=confirmed"'],
    "/monitoring": ["Telegram skani", "Yadro", "Tahlil navbatida"],
    "/system-status": ["Parser", "Yadro", "Disk", "Oxirgi voqealar", "Yangi post kanal_a/103"],
    "/partials/status": ['id="status"', "every 15s"],
    "/channels": ["@kanal_a", "Kanal B", "veb-ko&#39;rinish o&#39;chiq", "Kanal qo'shish", "doiradan tashqari",
                  "O&#39;zbekiston"],
    "/channels?sort=subscribers&dir=desc&q=kanal": ["@kanal_a", 'value="subscribers" selected', 'value="desc" selected'],
    "/channels/table": ['id="channels-table"'],
    "/feed": ["7 ta post", "kanal_a/101", "tahrirlangan", "Avtomatik yangilash", "ilgari jarimaga tortilgan"],
    "/feed?risk=high": ["1 ta post", "kanal_a/101"],
    "/feed/new?after=": ['data-item="'],
    f"/items/{ITEM_AD}": ["Kredit 0% foizsiz", "Tahlil #2", "Tahlil #1", "Iqtibos topilmadi", "Manba tasdiqlanmagan",
                          "Qayta tahlilga yuborish", "+998901234567", "eski versiya", "MADE_UP_99", "MF-0012",
                          "ilgari jarimaga tortilgan", "Sharofiddin Travel", "ball 85/100", "strong: nasiya"],
    f"/items/{ITEM_VIDEO}": ["<video", "Media is too big", "Video nutqi", "faqat Telegram ilovasida"],
    f"/items/{ITEM_ERROR}": ["TimeoutError: legal stage", "urinishlar 3"],
    "/violations": ["FINANCE_01", "GAMBLING_01", "100%", "3 ta signal"],
    "/violations?verified=no": ["1 ta signal", "1xbet promokod"],
    "/runs": ["Parser aylanishlari", "HTTP 500", "Media is too big", "TimeoutError: legal stage", "kanal_a/103"],
    "/costs": ["$0.0141", "Huquqiy tekshiruv", "gemini / gemini-4-hydrogen", "Tahlil ishga tushishlari"],
    "/rules": ["FINANCE_01", "FRAUD_INVEST_", "rules_version", "oldversion01", "Pretsedentlar"],
    "/sources": [f"{SOURCES} ta manba", "reklama_qonuni/modda_016", "Tasdiqlashni boshlash"],
    "/sources/reklama_qonuni/modda_016": ["Tasdiqlayman", "lex.uz da ochish", 'rel="noopener noreferrer"'],
}


@pytest.mark.parametrize("url", list(PAGES))
def test_page(client, url):
    r = client.get(url)
    assert r.status_code == 200, r.text[:500]
    for needle in PAGES[url]:
        assert needle in r.text, needle


def test_shared_navigation_links_home_to_other_sections(client):
    home = client.get("/").text
    assert 'aria-controls="workspace-navigation"' in home
    assert 'id="workspace-navigation"' in home
    assert 'href="/" aria-current="page"' in home
    for destination in ("/tv", "/tv/live", "/findings", "/feed", "/channels", "/yadro", "/settings"):
        assert f'href="{destination}"' in home

    monitoring = client.get("/monitoring").text
    assert 'href="/settings" aria-current="location"' in monitoring
    assert 'id="operator"' in monitoring


def test_unknown_item_and_source(client):
    assert client.get("/items/nope").status_code == 404
    assert client.get("/sources/nope/modda_1").status_code == 404
    assert client.get("/api/items/nope").status_code == 404


@pytest.mark.parametrize("url", list(PAGES))
def test_pages_without_core_db(fx, settings, url):
    fx.core_db.unlink()
    r = TestClient(create_app(settings)).get(url)
    assert r.status_code == 200, r.text[:500]


def test_core_missing_is_explained(fx, settings):
    fx.core_db.unlink()
    c = TestClient(create_app(settings))
    for url in ("/monitoring", "/violations", "/costs", f"/items/{ITEM_AD}"):
        assert "Yadro hali natija yozmagan" in c.get(url).text, url
    feed = c.get("/feed?risk=high").text
    assert "hisobga olinmadi" in feed and "7 ta post" in feed


def test_door_db_missing_gives_a_clear_error(fx, settings):
    fx.door1_db.unlink()
    c = TestClient(create_app(settings))
    r = c.get("/feed")
    assert r.status_code == 503 and "door1.db topilmadi" in r.text
    assert c.get("/api/items").json()["detail"].startswith("door1.db topilmadi")
    assert c.get("/rules").status_code == 200  # the knowledge base does not need door1.db


def test_api(client):
    status = client.get("/api/status").json()
    assert {"parser", "yadro", "disk", "counters", "events", "core", "last_cycle"} <= set(status)
    assert status["counters"]["queue"] == {"done": 3, "error": 1, "pending": 2, "processing": 1}
    assert status["counters"]["risk"] == {"high": 1, "none": 1}
    assert client.get("/api/items?risk=high").json()["total"] == 1
    item = client.get(f"/api/items/{ITEM_AD}").json()
    assert [a["id"] for a in item["analyses"]] == [5, 2, 1]
    assert item["analyses"][1]["violations"][0]["match_start"] == 0
    assert client.get("/api/violations?verified=no").json()["total"] == 1
    assert len(client.get("/api/sources").json()) == SOURCES
    assert client.get("/api/sources/pq_4732/band_002").json()["article"] == "2-band"
    assert client.get("/api/costs").json()["by_stage"]
    runs = client.get("/api/runs").json()
    assert runs["video_counts"] == {"deferred": 1, "stored": 1}
    channels = client.get("/api/channels?sort=subscribers&dir=desc").json()["channels"]
    assert [c["username"] for c in channels] == ["kanal_a", "kanal_b", "kanal_c", "kanal_d"]
    assert client.get("/openapi.json").status_code == 200


def test_feed_auto_refresh_endpoint(client):
    first = client.get("/feed/new?after=")
    cursor = first.headers["X-Feed-Cursor"]
    assert first.text.count("data-item=") == 7
    again = client.get(f"/feed/new?after={cursor}")
    assert again.text.strip() == "" and again.headers["X-Feed-Cursor"] == cursor


def test_signal_links_target_quote_or_signal(client):
    signals = client.get("/violations").text
    post_url = f"/items/{ITEM_AD}"
    post = client.get(post_url).text
    for anchor in ("v-1", "v-3"):
        assert f'href="{post_url}#{anchor}"' in signals
        assert post.count(f'id="{anchor}"') == 1
    assert '<mark class="ev" id="v-1"' in post
    assert '<div class="violation unverified" id="v-3">' in post

@pytest.mark.parametrize("url", ["/feed", "/feed/new"])
def test_feed_rich_text_is_sanitized(client, url):
    page = client.get(url).text
    assert "<b>Salom</b>" in page
    assert "<script>alert" not in page
    assert "javascript:" not in page and "steal()" not in page
    assert "<span>Bos</span>" in page


def test_message_presentation_matches_feed_updates_and_details(client, fx):
    meta = {
        "buttons": [{"text": "Batafsil", "url": "https://example.test/offer"}],
        "link_preview": {"title": "Taklif", "description": "Shartlar", "url": "https://example.test/info"},
        "reply_to": {"author": "Kanal B", "text": "Savol"},
    }
    with sqlite3.connect(fx.door1_db) as db:
        db.execute(
            "UPDATE items SET text_html = ?, raw_meta = ?, views = ?, author_signature = ? WHERE id = ?",
            ("<b>Taklif</b><br><i>Shartlar</i>", json.dumps(meta), 123, "Muallif", ITEM_AD),
        )
    for url in ("/feed?channel=kanal_a", "/feed/new?channel=kanal_a", f"/items/{ITEM_AD}"):
        page = client.get(url).text
        assert '<div class="post-message">' in page
        assert "<b>Taklif</b><br><i>Shartlar</i>" in page
        assert "Kanal B" in page and "Savol" in page
        assert 'href="https://example.test/offer"' in page and 'href="https://example.test/info"' in page
        assert "123 ko'rish" in page and "Muallif" in page
    assert "message" not in client.get("/api/items?channel=kanal_a").json()["items"][0]
