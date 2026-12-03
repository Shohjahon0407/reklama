"""Network exposure, HTTP Basic auth, /docs and the Origin check on actions."""

import base64

import pytest
from fastapi.testclient import TestClient

from builder import ITEM_AD, ITEM_VIDEO
from conftest import ORIGIN
from panel.__main__ import main
from panel.app import create_app
from panel.settings import load_settings


def basic(user: str, password: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def secured(fx):
    s = load_settings(door1_data_dir=fx.door_dir, core_db=fx.core_db, knowledge_dir=fx.knowledge, logs_dir=fx.logs,
                      channels_yaml=fx.channels_yaml, host="0.0.0.0", user="jamoa", password="maxfiy parol")
    return TestClient(create_app(s))


def test_basic_auth(secured):
    for url in ("/", "/api/status", "/static/panel.css", "/media/zz/link.jpg"):
        r = secured.get(url)
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic"), url
    assert secured.get("/", headers=basic("jamoa", "notog'ri")).status_code == 401
    assert secured.get("/", headers=basic("boshqa", "maxfiy parol")).status_code == 401
    assert secured.get("/", headers={"Authorization": "Basic !!!"}).status_code == 401
    assert secured.get("/", headers=basic("jamoa", "maxfiy parol")).status_code == 200


def test_docs_only_locally(client, secured):
    assert client.get("/docs").status_code == 200
    auth = basic("jamoa", "maxfiy parol")
    assert secured.get("/docs", headers=auth).status_code == 404
    assert secured.get("/openapi.json", headers=auth).status_code == 404


def test_exposed_without_password_refuses_to_start(monkeypatch, capsys):
    started = []
    monkeypatch.setattr("panel.__main__.uvicorn.run", lambda *a, **k: started.append(a))
    assert main(["--host", "0.0.0.0"]) == 2
    assert "PANEL_PASSWORD" in capsys.readouterr().err
    monkeypatch.setenv("PANEL_USER", "jamoa")
    assert main(["--host", "0.0.0.0"]) == 2  # a user without a password is not enough
    monkeypatch.setenv("PANEL_PASSWORD", "maxfiy")
    assert main(["--host", "0.0.0.0", "--port", "8091"]) == 0
    assert len(started) == 1


def test_local_default_needs_no_password():
    s = load_settings()
    assert (s.host, s.port, s.auth_enabled, s.exposure_problem()) == ("127.0.0.1", 8080, False, None)


def test_actions_from_another_site_are_refused(client):
    url = f"/actions/items/{ITEM_AD}/requeue"
    assert client.post(url, data={"operator": "Ali"}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post(url, data={"operator": "Ali"}, headers={"Referer": "http://evil.example/x"}).status_code == 403
    assert client.post(url, data={"operator": "Ali"}).status_code == 403  # a form post without Origin
    assert client.post(url, data={"operator": "Ali"}, headers=ORIGIN).status_code == 200
    api = f"/api/actions/items/{ITEM_VIDEO}/requeue"
    assert client.post(api, json={"operator": "Ali"}).status_code == 200  # scripts send JSON


def test_no_secrets_in_responses(client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-secret-test-key")
    for url in ("/", "/api/status", "/rules", "/api/rules", "/openapi.json"):
        assert "AIza-secret-test-key" not in client.get(url).text
