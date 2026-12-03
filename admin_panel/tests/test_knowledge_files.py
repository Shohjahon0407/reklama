"""Hand-edited knowledge files can be wrong in many ways; the panel must report them, never go down."""

import shutil

import pytest
from fastapi.testclient import TestClient

from builder import ITEM_AD, Fixture
from conftest import ORIGIN
from panel.app import create_app
from panel.data.knowledge import load_view
from panel.settings import load_settings

KNOWLEDGE_PAGES = ("/rules", "/sources", "/api/rules", "/api/sources", f"/items/{ITEM_AD}", "/violations")


def pages_ok(client):
    for url in KNOWLEDGE_PAGES:
        r = client.get(url)
        assert r.status_code == 200, (url, r.text[:300])


def test_odd_precedent_values_the_core_accepts(fx, client):
    (fx.knowledge / "precedents" / "zz_extra.yaml").write_text(
        "precedents:\n"
        "  - {name: Evil Page, kind: page, platform: [telegram, instagram], category: 7, decision_date: 2026-12-02,\n"
        "     note: 2026-12-02, source_url: \"javascript:alert(7)\", active: true, verified: false}\n",
        encoding="utf-8")
    pages_ok(client)
    rules = client.get("/rules").text
    assert "Evil Page" in rules and "telegram, instagram" in rules
    assert 'href="javascript:' not in rules
    evil = next(p for p in client.get("/api/rules").json()["precedents"] if p["name"] == "Evil Page")
    assert (evil["category"], evil["note"], evil["decision_date"]) == ("7", "2026-12-02", "2026-12-02")


def test_broken_source_files_are_listed_not_fatal(fx, client):
    base = fx.knowledge / "sources" / "reklama_qonuni"
    (base / "modda_901.yaml").write_bytes(b"document: Qonun\ntext: \x92ishonch\x92\n")  # cp1251 apostrophes
    (base / "modda_902.yaml").write_text("document: Qonun\narticle: '902'\nurl: x\ntext: t\n"
                                         "fetched_at: 2026-11-31\n", encoding="utf-8")  # impossible date
    (base / "modda_903.yaml").write_text("- just\n- a list\n", encoding="utf-8")
    (base / "modda_904.yaml").write_text("document: Qonun\narticle: '904'\ntitle: 17\nurl: 5\ntext: t\n"
                                         "edition_notes: 5\n", encoding="utf-8")
    pages_ok(client)
    data = client.get("/api/rules").json()
    broken = {e.split(":")[0] for e in data["file_errors"]}
    assert {f"sources/reklama_qonuni/modda_90{n}.yaml" for n in (1, 2, 3, 4)} <= broken
    s904 = client.get("/api/sources/reklama_qonuni/modda_904").json()
    assert (s904["title"], s904["url"], s904["edition_notes"], bool(s904["error"])) == ("17", "5", ["5"], True)
    # a broken source can't be confirmed: a clear 409, not a 500, and the file is left alone
    before = (base / "modda_904.yaml").read_bytes()
    r = client.post("/actions/sources/reklama_qonuni/modda_904/verify", data={"operator": "Ali"}, headers=ORIGIN)
    assert "fayl xato" in r.text and r.headers["x-action-status"] == "409"
    assert (base / "modda_904.yaml").read_bytes() == before
    assert "Tasdiqlayman" not in client.get("/sources/reklama_qonuni/modda_904").text


def test_broken_rule_files_are_listed_not_fatal(fx, client):
    rules = fx.knowledge / "rules"
    (rules / "BROKEN.yaml").write_bytes(b"category:\n  code: BROKEN\n  title: \x92x\x92\n")  # not UTF-8
    (rules / "zz_dangling.yaml").symlink_to(rules / "no_such_file.yaml")
    pages_ok(client)
    errors = " ".join(client.get("/api/rules").json()["file_errors"])
    assert "rules/BROKEN.yaml" in errors and "rules/zz_dangling.yaml" in errors


def test_registry_csv_edits_refresh_the_cached_problems(fx):
    first = load_view(fx.knowledge)
    (fx.knowledge / "registries" / "risky_domains.csv").write_text("domain\nexample.com\n", encoding="utf-8")
    second = load_view(fx.knowledge)
    assert second is not first
    assert any("risky_domains" in p for p in second.problems)


def test_known_0002_core_db_shows_no_warning(tmp_path):
    fx = Fixture(tmp_path / "fx2", core_revision="0002").build()
    c = TestClient(create_app(load_settings(door1_data_dir=fx.door_dir, core_db=fx.core_db,
                                            knowledge_dir=fx.knowledge, logs_dir=fx.logs,
                                            channels_yaml=fx.channels_yaml)))
    status = c.get("/api/status").json()
    assert status["core"]["revision"] == "0002" and status["core"]["warning"] is None
    assert status["counters"]["out_of_scope_total"] == 1
    assert "migratsiyasi" not in c.get("/").text
    shutil.rmtree(tmp_path / "fx2")
