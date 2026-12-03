import sqlite3

from fastapi.testclient import TestClient

from builder import ITEM_AD
from panel import actions
from panel.app import create_app
from panel.data.system import LockInfo
from panel.settings import load_settings

ORIGIN = {"Origin": "http://testserver"}


def test_scan_action_deduplicates_while_collector_is_busy(client, monkeypatch, fx):
    launched = []
    monkeypatch.setattr(actions, "lock_holder", lambda path: LockInfo(True, 42))
    monkeypatch.setattr(actions, "_launch_scan", lambda settings, scan_id: launched.append(scan_id))
    assert client.post("/actions/scans", data={"operator": "Ali"}).status_code == 403
    for _ in range(2):
        response = client.post("/actions/scans", data={"operator": "Ali"}, headers=ORIGIN)
        assert response.status_code == 202
    assert len(launched) == 1
    with sqlite3.connect(fx.door1_db) as db:
        assert db.execute("SELECT id, status FROM scan_cycles").fetchall() == [(launched[0], "queued")]
    assert client.get("/api/status").json()["manual_scan_queued"] is True


def test_interrupted_scan_can_be_retried(client, monkeypatch, fx):
    launched = []
    monkeypatch.setattr(actions, "lock_holder", lambda path: LockInfo(True))
    monkeypatch.setattr(actions, "_launch_scan", lambda settings, scan_id: launched.append(scan_id))
    assert client.post("/actions/scans", data={"operator": "Ali"}, headers=ORIGIN).status_code == 202
    with sqlite3.connect(fx.door1_db) as db:
        db.execute("UPDATE scan_cycles SET status = 'running', active_posts = 4")
    status = client.get("/api/status").json()["scan"]
    assert (status["status"], status["active_posts"]) == ("interrupted", 0)
    assert client.post("/actions/scans", data={"operator": "Ali"}, headers=ORIGIN).status_code == 202
    assert len(set(launched)) == 2
    with sqlite3.connect(fx.door1_db) as db:
        assert db.execute("SELECT status FROM scan_cycles ORDER BY requested_at").fetchall() == [
            ("interrupted",), ("queued",),
        ]


def test_monitoring_groups_multiple_signals_by_post_and_channel(client, fx):
    with sqlite3.connect(fx.core_db) as db:
        db.execute("UPDATE violations SET confirmed = 1 WHERE id = 2")
        db.execute("UPDATE analyses SET finished_at = ? WHERE id = 2", (fx.t(0),))
    status = client.get("/api/status").json()
    assert (status["ads_channels_today"], status["confirmed_channels_today"]) == (1, 1)
    listing = client.get("/channels?result=confirmed&period=today").text
    assert "@kanal_a" in listing and "@kanal_d" not in listing
    details = client.get("/findings?channel=kanal_a&period=today").text
    assert details.count('class="finding-card surface"') == 1
    assert 'Qonun buzilishi aniqlandi' in details and 'Reklama to‘g‘risidagi qonun, 43-modda' in details
    assert 'Xavf' not in details and 'Yadro xulosasi' not in details
    assert f'href="/items/{ITEM_AD}#v-1"' in details
    assert f'href="/items/{ITEM_AD}#v-2"' in details
    review = client.get("/findings?tab=review&channel=kanal_a").text
    assert f'href="/items/{ITEM_AD}#v-3"' in review
    assert 'Qonun buzilishi aniqlandi' not in review
    assert "Yadro xulosasi" in client.get("/feed?view=analysed").text


def test_demo_refuses_manual_scan(tmp_path):
    demo = TestClient(create_app(load_settings(data_root=tmp_path)))
    assert demo.post("/actions/scans", data={"operator": "Ali"}, headers=ORIGIN).status_code == 403
    assert not list(tmp_path.iterdir())


def test_dashboard_calendar_filters_one_tashkent_day(client, fx):
    with sqlite3.connect(fx.core_db) as db:
        db.execute("UPDATE analyses SET finished_at = '2026-11-28 19:00:00' WHERE id = 2")
    with sqlite3.connect(fx.door1_db) as db:
        db.execute("UPDATE snapshots SET captured_at = '2026-11-28 19:00:00' WHERE item_id = ? AND version = 1",
                   (ITEM_AD,))
    day = "2026-11-29"
    legacy = client.get(f"/?day={day}", follow_redirects=False)
    assert legacy.headers["location"] == f"/monitoring?day={day}"
    page = client.get(legacy.headers["location"]).text
    assert "29.11.2026 natijalari" in page
    assert f'hx-get="/partials/monitoring?day={day}"' in page
    assert 'hx-post="/actions/scans"' in page
    assert "@kanal_a" in client.get(f"/channels?result=confirmed&day={day}").text
    assert "@kanal_a" not in client.get("/channels?result=confirmed&day=2026-11-28").text
    assert ITEM_AD in client.get(f"/feed?day={day}").text
    assert ITEM_AD not in client.get("/feed?day=2026-11-28").text


def test_confirmed_findings_include_post_without_ad_classification(client, fx):
    with sqlite3.connect(fx.core_db) as db:
        db.execute("UPDATE analyses SET is_ad = NULL WHERE id = 2")
        db.execute("UPDATE violations SET confirmed = 1 WHERE id = 2")
    result = client.get("/findings?tab=confirmed&channel=kanal_a").text
    assert f'href="/items/{ITEM_AD}#v-2"' in result
    assert f'href="/items/{ITEM_AD}#v-3"' not in result
