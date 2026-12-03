"""The four writes: each through its module, each journalled, each with a clear error."""

import asyncio
import json
import sqlite3

import httpx
import pytest
import yaml

from builder import ITEM_AD, ITEM_ERROR, ITEM_PROC, ITEM_XSS, PARSER_FIXTURES
from conftest import ORIGIN
from main_yadro.readers.door1 import get_pending_items
from parser import __main__ as parser_cli
from parser.channels import load_channels
from parser.fetcher import Fetcher
from parser.settings import load_settings


def journal(fx) -> list[dict]:
    path = fx.logs / "actions.log"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def status_of(fx, item_id: str) -> str:
    con = sqlite3.connect(fx.door1_db)
    try:
        return con.execute("SELECT analysis_status FROM items WHERE id = ?", (item_id,)).fetchone()[0]
    finally:
        con.close()


def source_row(fx, username: str):
    con = sqlite3.connect(fx.door1_db)
    try:
        return con.execute("SELECT is_active, added_by, category FROM sources WHERE username = ?",
                           (username,)).fetchone()
    finally:
        con.close()


def post(client, url, **data):
    return client.post(url, data=data, headers=ORIGIN)


# --- re-analysis ----------------------------------------------------------------------------


def test_requeue_done_item(client, fx):
    r = post(client, f"/actions/items/{ITEM_AD}/requeue", operator="Ali Valiyev")
    assert r.status_code == 200 and "action-msg ok" in r.text and "navbatiga qo" in r.text
    assert status_of(fx, ITEM_AD) == "pending"
    assert "panel_operator=Ali%20Valiyev" in r.headers["set-cookie"]
    [entry] = journal(fx)
    assert (entry["action"], entry["ok"], entry["operator"], entry["params"]) == (
        "requeue_item", True, "Ali Valiyev", {"item_id": ITEM_AD})
    assert entry["data"] == {"item_id": ITEM_AD, "from": "done", "to": "pending"}
    assert entry["ip"] == "testclient"


def test_requeue_error_item_mentions_the_single_retry(client, fx):
    r = post(client, f"/actions/items/{ITEM_ERROR}/requeue", operator="Ali")
    assert "bitta urinish" in r.text
    assert status_of(fx, ITEM_ERROR) == "pending"


@pytest.mark.parametrize("item_id, status", [(ITEM_XSS, "pending"), (ITEM_PROC, "processing")])
def test_requeue_refuses_other_states(client, fx, item_id, status):
    r = post(client, f"/actions/items/{item_id}/requeue", operator="Ali")
    assert "action-msg err" in r.text and f"&#39;{status}&#39; holatida" in r.text
    assert r.headers["x-action-status"] == "409"
    assert status_of(fx, item_id) == status
    assert journal(fx)[-1]["ok"] is False


def test_requeue_unknown_item_and_missing_name(client, fx):
    assert "Post topilmadi" in post(client, "/actions/items/nope/requeue", operator="Ali").text
    r = post(client, f"/actions/items/{ITEM_AD}/requeue", operator=" ")
    assert "Ismingizni kiriting" in r.text
    assert status_of(fx, ITEM_AD) == "done"
    assert [e["ok"] for e in journal(fx)] == [False]  # no name: nothing done, nothing to journal


def test_requeue_api(client, fx):
    r = client.post(f"/api/actions/items/{ITEM_AD}/requeue", json={"operator": "Skript"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.post(f"/api/actions/items/{ITEM_AD}/requeue", json={"operator": "Skript"}).status_code == 409
    assert client.post("/api/actions/items/nope/requeue", json={"operator": "Skript"}).status_code == 404
    assert client.post(f"/api/actions/items/{ITEM_AD}/requeue", json={"operator": "x"}).status_code == 422
    assert client.post(f"/api/actions/items/{ITEM_AD}/requeue", json={}).status_code == 422


# --- channels -------------------------------------------------------------------------------


def test_deactivate_and_reactivate_channel(client, fx):
    r = post(client, "/actions/channels/kanal_a/active", active="0", operator="Ali")
    assert "o&#39;chirildi" in r.text and r.headers["hx-trigger"] == "channels-changed"
    assert {c.username: c.active for c in load_channels(fx.channels_yaml)}["kanal_a"] is False
    assert source_row(fx, "kanal_a")[0] == 0
    assert fx.channels_yaml.read_text().startswith("# test watch list\n")

    r = post(client, "/actions/channels/kanal_b/active", active="1", operator="Ali")
    assert "faollashtirildi" in r.text
    assert "active: false" not in fx.channels_yaml.read_text().split("kanal_b")[1].split("- username")[0]
    assert source_row(fx, "kanal_b")[0] == 1
    assert [e["action"] for e in journal(fx)] == ["set_channel_active", "set_channel_active"]


def test_toggle_unknown_channel(client, fx):
    r = post(client, "/actions/channels/nosuchch/active", active="0", operator="Ali")
    assert "action-msg err" in r.text and r.headers["x-action-status"] == "404"


class FakeTelegram:
    def __init__(self):
        self.pages = {
            "/s/newchan": (200, (PARSER_FIXTURES / "s_kunuz.html").read_text(encoding="utf-8")),
            "/s/nosuchch": (302, ""),
            "/nosuchch": (200, (PARSER_FIXTURES / "info_paymeuz.html").read_text(encoding="utf-8")),
            "/s/publicgroup": (302, ""),
            "/publicgroup": (200, '<div class="tgme_page_title">Group</div>'
                                  '<div class="tgme_page_extra">10 members</div>'),
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        status, body = self.pages.get(request.url.raw_path.decode("ascii"), (404, ""))
        if status == 302:
            return httpx.Response(302, headers={"Location": f"https://t.me{request.url.path[2:]}"})
        return httpx.Response(status, text=body)

    def fetcher(self, settings):
        async def no_sleep(_):
            return None

        client = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return Fetcher(settings, client=client, sleep=no_sleep)


@pytest.fixture
def fake_telegram(monkeypatch):
    tg = FakeTelegram()
    monkeypatch.setattr("parser.manage.Fetcher", tg.fetcher)
    return tg


def test_add_channel(client, fx, fake_telegram):
    r = post(client, "/actions/channels", username="https://t.me/NewChan", category="tech", tier="control",
             operator="Ali")
    assert "action-msg ok" in r.text and "@newchan kuzatuv ro&#39;yxatiga qo&#39;shildi" in r.text
    cfg = {c.username: c for c in load_channels(fx.channels_yaml)}
    assert (cfg["newchan"].category, cfg["newchan"].active, cfg["newchan"].tier) == ("tech", True, "control")
    assert source_row(fx, "newchan") == (1, "panel:Ali", "tech")
    entry = journal(fx)[-1]
    assert (entry["action"], entry["ok"], entry["data"]["probe_status"]) == ("add_channel", True, "ok")


def test_added_channel_is_collected_and_visible_in_feed_and_core_queue(client, fx, fake_telegram, monkeypatch):
    page = client.get("/channels").text
    form = page.split('id="channel-add"', 1)[1].split("</details>", 1)[0]
    assert 'hx-post="/actions/channels"' in form
    assert '<option value="high" selected>' in form
    assert '<option value="off">' not in form

    post_text = "Yangi kanaldagi sinov posti"
    header = '<div class="tgme_channel_info_header_title">New Channel</div>'
    fake_telegram.pages["/s/newchan"] = (200, header + f"""
        <div class="tgme_widget_message" data-post="newchan/10">
          <div class="tgme_widget_message_text js-message_text">{post_text}</div>
          <a class="tgme_widget_message_date" href="https://t.me/newchan/10">
            <time datetime="{fx.now.isoformat()}"></time>
          </a>
        </div>""")
    fake_telegram.pages["/s/newchan?before=10"] = (200, header)
    feed_url = "/feed?channel=newchan"

    added = post(client, "/actions/channels", username="https://t.me/s/NewChan", tier="high", operator="Ali")
    assert added.headers["hx-trigger"] == "channels-changed"
    assert f'href="{feed_url}"' in added.text
    assert "keyingi aylanishda" in added.text
    [source] = client.get("/api/channels?q=newchan").json()["channels"]
    assert source["is_active"] and source["tier"] == "high" and source["status"] == "pending"
    assert source["last_fetched_at"] is None and source["total_posts"] == 0

    monkeypatch.setattr(parser_cli, "Fetcher", fake_telegram.fetcher)
    settings = load_settings(data_dir=fx.door_dir, channels_path=fx.channels_yaml)
    app = parser_cli.App(settings)
    try:
        assert asyncio.run(parser_cli.cmd_run_once(app)) == 0
        assert post_text in client.get(feed_url).text
        [source] = client.get("/api/channels?q=newchan").json()["channels"]
        assert source["status"] == "ok" and source["total_posts"] == 1 and source["last_fetched_at"]
        [item] = [item for item in get_pending_items(data_dir=fx.door_dir)
                  if item.source["username"] == "newchan"]
        assert item.text == post_text and item.evidence_snapshot_id

        again = post(client, "/actions/channels", username="@NEWCHAN", tier="high", operator="Ali")
        assert "allaqachon ro&#39;yxatda" in again.text
        assert sum(c.username == "newchan" for c in load_channels(fx.channels_yaml)) == 1
        assert asyncio.run(parser_cli.cmd_run_once(app)) == 0
        with sqlite3.connect(fx.door1_db) as con:
            assert con.execute("SELECT count(*) FROM sources WHERE username = 'newchan'").fetchone() == (1,)
            assert con.execute("""
                SELECT count(*), min(s.id)
                FROM items i JOIN snapshots s ON s.item_id = i.id
                WHERE i.external_ref = 'newchan/10' AND i.analysis_status = 'pending'
            """).fetchone() == (1, int(item.evidence_snapshot_id))
    finally:
        app.engine.dispose()


def test_adding_inactive_channel_reactivates_it(client, fx, fake_telegram):
    fake_telegram.pages["/s/kanal_b"] = fake_telegram.pages["/s/newchan"]
    result = post(client, "/actions/channels", username="@kanal_b", tier="high", operator="Ali")
    assert "qayta faollashtirildi" in result.text
    assert 'href="/feed?channel=kanal_b"' in result.text
    [source] = client.get("/api/channels?q=kanal_b").json()["channels"]
    assert source["is_active"] and source["tier"] == "high"
    assert sum(c.username == "kanal_b" for c in load_channels(fx.channels_yaml)) == 1


def test_add_channel_with_disabled_preview_warns_about_collection(client, fx, fake_telegram):
    fake_telegram.pages["/s/hiddenchan"] = (302, "")
    fake_telegram.pages["/hiddenchan"] = (200, (PARSER_FIXTURES / "info_kunuz.html").read_text(encoding="utf-8"))
    result = post(client, "/actions/channels", username="@hiddenchan", tier="high", operator="Ali")
    assert "action-msg ok" in result.text and "veb-ko&#39;rinishi o&#39;chirilgan" in result.text
    assert source_row(fx, "hiddenchan") == (1, "panel:Ali", None)


@pytest.mark.parametrize("username, category, needle, code", [
    ("nosuchch", "", "Bunday ochiq kanal topilmadi", "404"),
    ("publicgroup", "", "Bunday ochiq kanal topilmadi", "404"),
    ("https://t.me/+AbCdEf", "", "Yopiq taklif havolasi", "422"),
    ("a-b", "", "Username noto&#39;g&#39;ri", "422"),
    ("newchan", "news\n  active: false", "Toifa faqat", "422"),
    ("newchan", "", "Daraja (tier) tanlang", "422"),  # no tier: the parser would list it but never collect it
])
def test_add_channel_errors(client, fx, fake_telegram, username, category, needle, code):
    before = fx.channels_yaml.read_bytes()
    tier = "" if "tier" in needle else "high"
    r = post(client, "/actions/channels", username=username, category=category, tier=tier, operator="Ali")
    assert "action-msg err" in r.text and needle in r.text
    assert r.headers["x-action-status"] == code
    assert fx.channels_yaml.read_bytes() == before
    assert journal(fx)[-1]["ok"] is False


def test_add_channel_api(client, fx, fake_telegram):
    r = client.post("/api/actions/channels", json={"username": "@newchan", "tier": "high", "operator": "Skript"})
    assert r.status_code == 200 and r.json()["data"]["source_id"]


def test_set_tier(client, fx):
    r = post(client, "/actions/channels/kanal_c/tier", tier="high", operator="Ali")
    assert "action-msg ok" in r.text and "control → high" in r.text
    assert {c.username: c.tier for c in load_channels(fx.channels_yaml)}["kanal_c"] == "high"
    con = sqlite3.connect(fx.door1_db)
    assert con.execute("SELECT tier FROM sources WHERE username = 'kanal_c'").fetchone()[0] == "high"
    con.close()
    assert "# test watch list" in fx.channels_yaml.read_text()  # a text edit: comments stay
    assert journal(fx)[-1]["action"] == "set_tier"
    door_log = (fx.door_dir / "logs" / "actions.log").read_text().splitlines()
    assert json.loads(door_log[-1])["actor"] == "panel:Ali"
    for username, tier, code in [("kanal_c", "top", "422"), ("nosuchch", "high", "404")]:
        bad = post(client, f"/actions/channels/{username}/tier", tier=tier, operator="Ali")
        assert "action-msg err" in bad.text and bad.headers["x-action-status"] == code
    api = client.post("/api/actions/channels/kanal_c/tier", json={"tier": "off", "operator": "Skript"})
    assert api.status_code == 200 and api.json()["data"]["tier"] == "off"


# --- sources --------------------------------------------------------------------------------


def test_verify_source(client, fx):
    path = fx.knowledge / "sources" / "reklama_qonuni" / "modda_016.yaml"
    old = path.read_bytes()
    r = post(client, "/actions/sources/reklama_qonuni/modda_016/verify", operator="Ali Valiyev")
    assert "action-msg ok" in r.text
    assert r.headers["hx-redirect"].startswith("/sources/reklama_qonuni/modda_017?ok=")
    new = path.read_bytes()
    lines_old, lines_new = old.decode().splitlines(), new.decode().splitlines()
    assert [ln for ln in lines_old if ln not in lines_new] == ["verified: false"]
    added = [ln for ln in lines_new if ln not in lines_old]
    assert added[0] == "verified: true" and added[2] == "verified_by: Ali Valiyev"
    assert added[1].startswith("verified_at: '")
    data = yaml.safe_load(new)
    assert (data["verified"], data["verified_by"]) == (True, "Ali Valiyev")

    again = post(client, "/actions/sources/reklama_qonuni/modda_016/verify", operator="Ali Valiyev")
    assert "allaqachon tasdiqlangan" in again.text and again.headers["x-action-status"] == "409"
    page = client.get("/sources/reklama_qonuni/modda_016").text
    assert "tasdiqlangan: Ali Valiyev" in page and "Tasdiqlayman" not in page
    assert [e["ok"] for e in journal(fx)] == [True, False]


def test_verify_unknown_source(client, fx):
    r = post(client, "/actions/sources/reklama_qonuni/modda_999/verify", operator="Ali")
    assert "Manba topilmadi" in r.text
    assert client.post("/api/actions/sources/../rules/FINANCE/verify", json={"operator": "Ali"}).status_code in (
        404, 405)


def test_verify_source_api_and_knowledge_stays_loadable(client, fx):
    from yadro.knowledge import knowledge_version, load_knowledge

    version = knowledge_version(fx.knowledge)
    r = client.post("/api/actions/sources/pq_4732/band_002/verify", json={"operator": "Skript"})
    assert r.status_code == 200
    k = load_knowledge(fx.knowledge)
    assert k.sources["pq_4732/band_002"].verified and k.version == version


def test_channel_actions_are_off_in_sandbox_mode(fx, tmp_path):
    from fastapi.testclient import TestClient

    from panel.app import create_app
    from panel.settings import load_settings

    sandbox_dir = tmp_path / "core_data" / "sandbox"
    sandbox_dir.mkdir(parents=True)
    s = load_settings(door1_data_dir=fx.door_dir, core_db=sandbox_dir / "core.db", knowledge_dir=fx.knowledge,
                      logs_dir=fx.logs)
    assert s.sandbox and s.channels_yaml is None
    c = TestClient(create_app(s))
    r = post(c, "/actions/channels/kanal_a/active", active="0", operator="Ali")
    assert "Sandbox rejimida" in r.text and r.headers["x-action-status"] == "409"
    assert source_row(fx, "kanal_a")[0] == 1
