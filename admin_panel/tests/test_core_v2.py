"""Core migration 0002 (triage, scope, precedents, source_scope, costs) and older/newer core.db files."""

import shutil
import sqlite3

import pytest
from fastapi.testclient import TestClient

from builder import ITEM_AD, ITEM_FOREIGN, Fixture
from conftest import ORIGIN
from panel.app import create_app
from panel.data.db import Reader
from panel.settings import load_settings
from test_pages import PAGES


def test_out_of_scope_is_left_out_of_reports_by_default(client):
    status = client.get("/api/status").json()["counters"]
    assert status["risk"] == {"high": 1, "none": 1}  # kanal_d's high-risk ad is out_of_scope
    assert (status["ads_total"], status["flagged_total"], status["out_of_scope_total"]) == (1, 1, 1)
    assert "doiradan tashqaridagi 1 ta tahlil" in client.get("/system-status").text

    assert client.get("/api/violations").json()["total"] == 3
    everything = client.get("/api/violations?all_scopes=1").json()
    assert everything["total"] == 4
    assert {s["rule_id"] for s in everything["stats"]} >= {"FINANCE_02"}
    assert "FINANCE_02" not in {s["rule_id"] for s in client.get("/api/violations").json()["stats"]}
    badge = '<span class="badge warn">doiradan tashqari</span>'  # the row badge, not the checkbox label
    page = client.get("/violations?all_scopes=1").text
    assert badge in page and "kanal_d/301" in page
    assert badge not in client.get("/violations").text
    assert {row["external_ref"]: row["scope"] for row in everything["rows"]}["kanal_d/301"] == "out_of_scope"
    # the per-rule links keep the scope the counts were made with
    stats = page.split('id="rule-stats"', 1)[1]
    assert 'href="/violations?rule=FINANCE_02&amp;all_scopes=1"' in stats
    assert "1 ta signal" in client.get("/violations?rule=FINANCE_02&all_scopes=1").text
    assert 'all_scopes' not in client.get("/violations").text.split('id="rule-stats"', 1)[1]

    assert client.get("/api/items?risk=high").json()["total"] == 1
    assert client.get("/api/items?risk=high&all_scopes=1").json()["total"] == 2
    assert client.get("/api/items?only_violations=1&all_scopes=1").json()["total"] == 2
    assert status["violation_categories"] == {"FINANCE": 1, "LANGUAGE_CURRENCY": 1, "GAMBLING": 1}
    # analysis #3 (kanal_c, no source_scope row) has scope NULL and stays in every report
    assert client.get("/api/items?risk=none").json()["total"] == 1

    channels = {c["username"]: c for c in client.get("/api/channels").json()["channels"]}
    assert (channels["kanal_d"]["scope"], channels["kanal_d"]["analysed"]) == ("out_of_scope", 0)
    assert channels["kanal_d"]["scope_reasons"] == ["ru words 95%", "foreign places: moskva"]
    assert (channels["kanal_a"]["scope"], channels["kanal_c"]["scope"]) == ("uz", None)
    assert [c["username"] for c in client.get("/api/channels?sort=scope").json()["channels"]] == [
        "kanal_d", "kanal_b", "kanal_a", "kanal_c"]  # out_of_scope, unknown, uz; no scope last

    rules = {r["id"]: r for r in client.get("/api/rules").json()["rules"]}
    assert rules["FINANCE_02"]["signal_count"] == 0 and rules["FINANCE_01"]["signal_count"] == 1


def test_post_page_shows_triage_scope_and_precedent(client):
    ad = client.get(f"/items/{ITEM_AD}").text
    assert "⚑ ilgari jarimaga tortilgan" in ad and "Sharofiddin Travel" in ad and "LICENSE_REGISTRY" in ad
    assert "ball 85/100" in ad and "strong: nasiya; ad marker" in ad
    # the fixture's precedent source_url is javascript:alert(9): shown as escaped data in "Xom JSON",
    # never as a link
    assert 'href="javascript:' not in ad and "href=\"#\" target=\"_blank\" rel=\"noopener noreferrer\">maqola" in ad

    foreign = client.get(f"/items/{ITEM_FOREIGN}").text
    assert "doira: doiradan tashqari" in foreign and "hisobotlarda standart holatda hisobga olinmaydi" in foreign
    assert "xavfli fayl (yuklanmadi)" in foreign and "installer: refused" in foreign
    assert "promokod" in foreign and "referal havola" in foreign and "BONUS100" in foreign

    api = client.get(f"/api/items/{ITEM_AD}").json()["analyses"][1]
    assert (api["triage_tier"], api["scope"], api["precedent_hits"][0]["method"]) == ("full", "uz", "phrase")


def test_feed_badges(client):
    feed = client.get("/feed?risk=high&all_scopes=1").text
    assert "⚑ ilgari jarimaga tortilgan" in feed and "doira: doiradan tashqari" in feed
    assert "xavfli fayl" in client.get("/feed?channel=kanal_d").text
    ordinary = client.get("/feed?channel=kanal_a").text  # an ordinary document the preview does not serve
    assert ">hujjat<" in ordinary and "xavfli fayl" not in ordinary
    assert "triage: cheap" in client.get("/feed?channel=kanal_c").text


def test_triage_control_sample(client, fx):
    assert "nazorat" not in client.get(f"/items/{ITEM_AD}").text
    con = sqlite3.connect(fx.core_db)
    con.execute("UPDATE analyses SET triage_tier = 'skip', triage_control = 1 WHERE id = 2")
    con.commit()
    con.close()
    page = client.get(f"/items/{ITEM_AD}").text
    assert "triage: skip (nazorat)" in page and "nazorat namunasi" in page


def test_costs_runs(client):
    runs = client.get("/api/costs").json()["runs"]
    assert [(r["id"], r["trigger"], r["items"]) for r in runs] == [(2, "daemon", 1), (1, "run-once", 3)]
    page = client.get("/costs").text
    assert "Tahlil ishga tushishlari" in page and "sinov" in page
    assert "Huquqiy tekshiruv: $0.0100 (1)" in page and "Klassifikatsiya: $0.0010 (2)" in page
    assert "cache_hits" not in page  # nested buckets are summarised, never printed raw


def test_rules_match_what_the_core_loads(fx, client):
    from yadro.knowledge import load_knowledge

    k = load_knowledge(fx.knowledge)
    data = client.get("/api/rules").json()
    assert {r["id"] for r in data["rules"]} == set(k.rules)  # rules/**/*.yaml, e.g. rules/fraud_invest/
    assert {r["category"] for r in data["rules"]} == set(k.categories)
    assert data["version"] == k.version
    assert len(data["precedents"]) >= 1 and all(p["name"] for p in data["precedents"])
    assert not data["file_errors"]


@pytest.fixture(scope="module")
def template_0001(tmp_path_factory) -> Fixture:
    return Fixture(tmp_path_factory.mktemp("core0001"), core_revision="0001").build()


@pytest.fixture
def client_0001(template_0001, tmp_path):
    root = tmp_path / "fx"
    shutil.copytree(template_0001.root, root, symlinks=True)
    fx = Fixture(root, now=template_0001.now)
    return TestClient(create_app(load_settings(door1_data_dir=fx.door_dir, core_db=fx.core_db,
                                               knowledge_dir=fx.knowledge, logs_dir=fx.logs,
                                               channels_yaml=fx.channels_yaml))), fx


@pytest.mark.parametrize("url", [u for u in PAGES if "{" not in u])
def test_pages_on_a_0001_core_db(client_0001, url):
    client, _ = client_0001
    r = client.get(url)
    assert r.status_code == 200, r.text[:300]
    assert "migratsiyasi" not in r.text  # 0001 is a known revision: no warning


def test_0001_core_db_has_no_scope_filtering(client_0001):
    client, fx = client_0001
    with Reader(fx.door1_db, fx.core_db) as r:
        assert r.core.revision == "0001"
        assert not r.core.has_column("analyses", "scope") and not r.core.has_table("source_scope")
        assert r.core.scope_filter("a") == "1 = 1"
    counters = client.get("/api/status").json()["counters"]
    assert counters["risk"] == {"high": 2, "none": 1} and counters["out_of_scope_total"] is None
    assert client.get("/api/violations").json()["total"] == 4
    assert client.get("/api/costs").json()["runs"] == []
    item = client.get(f"/api/items/{ITEM_AD}").json()["analyses"][1]
    assert (item["triage_tier"], item["scope"], item["precedent_hits"]) == (None, None, [])
    assert "ilgari jarimaga" not in client.get(f"/items/{ITEM_AD}").text


def test_unknown_newer_revision_still_renders_with_a_warning(fx, settings):
    con = sqlite3.connect(fx.core_db)
    con.execute("UPDATE alembic_version SET version_num = '0099'")
    con.commit()
    con.close()
    c = TestClient(create_app(settings))
    status_page = c.get("/system-status")
    assert status_page.status_code == 200 and "migratsiyasi 0099" in status_page.text
    assert c.get(f"/items/{ITEM_AD}").status_code == 200


def test_requeue_still_works_on_v2_reader(client, fx):
    r = client.post(f"/actions/items/{ITEM_FOREIGN}/requeue", data={"operator": "Ali"}, headers=ORIGIN)
    assert "action-msg ok" in r.text
    con = sqlite3.connect(fx.door1_db)
    assert con.execute("SELECT analysis_status FROM items WHERE id = ?", (ITEM_FOREIGN,)).fetchone()[0] == "pending"
    con.close()
