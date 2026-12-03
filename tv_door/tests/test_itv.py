import hashlib
import json
import os
import stat

import httpx
import pytest

from tv.itv import APP_CONST, ItvClient, Tokens, Unauthorized, load_tokens, redact

UNAUTH = {"code": 0, "language": "en", "message": "Unauthorized action", "subscription_status": "buy"}


def ok(data):
    return {"code": 200, "message": "ok", "data": data, "meta": None}


def client_for(settings, handler, tokens=None, persist=False):
    t = tokens or Tokens(access="A1", refresh="R1", expire_at=10 ** 10, account_id="777")
    return ItvClient(settings, tokens=t, transport=httpx.MockTransport(handler), sleep=lambda s: None,
                     clock=lambda: 1_796_000_000.123, persist=persist)


def test_requests_are_signed_like_the_web_player(settings):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200, json=ok([]))

    c = client_for(settings, handler)
    c.epg_items(74, 1796169600)
    c.show(74)
    plain, auth = seen
    url = "https://gw.itv.uz/api/v1/iptv/channels/epg/get-items?channelId=74&timeDifference=18000&timestamp=1796169600"
    assert str(plain.url) == url
    assert plain.headers["x-itv-request-time"] == "1796000000123"
    assert plain.headers["x-itv-secure-token"] == hashlib.md5((APP_CONST + url + "1796000000123").encode()).hexdigest()
    assert plain.headers["x-itv-dev-type"] == "web" and len(plain.headers["x-itv-dev-uid"]) == 21
    assert "authorization" not in plain.headers and "x-itv-id" not in plain.headers
    assert auth.headers["authorization"] == "Bearer A1" and auth.headers["x-itv-id"] == "777"
    assert str(auth.url).endswith("iptv/channels/show?channelId=74&videoFormat=dash")


def test_unauthorized_refreshes_once_then_retries(settings):
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, req.headers.get("authorization")))
        if req.url.path.endswith("refresh-token"):
            assert json.loads(req.content) == {"refreshToken": "R1"}
            return httpx.Response(200, json=ok({"accessToken": "A2", "refreshToken": "R2", "expireAt": 1796100000}))
        if req.headers.get("authorization") == "Bearer A1":
            return httpx.Response(200, json=UNAUTH)
        return httpx.Response(200, json=ok({"files": {"streamUrl": "https://s/x.mpd?type=live"}}))

    c = client_for(settings, handler)
    feed = c.show(74)
    assert feed["files"]["streamUrl"].startswith("https://s/")
    assert [m for m, _, _ in calls] == ["GET", "PUT", "GET"]
    assert calls[2][2] == "Bearer A2" and c.tokens.refresh == "R2" and c.tokens.expire_at == 1796100000


def test_still_unauthorized_after_refresh_raises_with_subscription_status(settings):
    def handler(req):
        if req.url.path.endswith("refresh-token"):
            return httpx.Response(200, json=ok({"accessToken": "A2", "refreshToken": "R2", "expireAt": 1}))
        return httpx.Response(200, json=UNAUTH)

    with pytest.raises(Unauthorized) as e:
        client_for(settings, handler).show(74)
    assert e.value.subscription_status == "buy"


def test_expiring_token_is_refreshed_before_the_request(settings):
    paths = []

    def handler(req):
        paths.append(req.url.path)
        if req.url.path.endswith("refresh-token"):
            return httpx.Response(200, json=ok({"accessToken": "A2", "refreshToken": "R2", "expireAt": 1796999999}))
        return httpx.Response(200, json=ok({}))

    c = client_for(settings, handler, Tokens("A1", "R1", expire_at=1_796_000_010, account_id="1"))
    c.show(74)
    assert paths[0].endswith("refresh-token") and paths[1].endswith("channels/show")


def test_refreshed_tokens_persist_0600_and_follow_the_env_login(settings, tmp_path):
    env = tmp_path / "x.env"
    env.write_text("ITV_ACCESS_TOKEN=A1\nITV_REFRESH_TOKEN=R1\nitv:expire-at=10\nitv:account-id=55\n")
    s = settings.model_copy(update={"env_file": env})
    for k in ("ITV_ACCESS_TOKEN", "ITV_REFRESH_TOKEN"):
        os.environ.pop(k, None)
    t = load_tokens(s)
    assert (t.access, t.refresh, t.expire_at, t.account_id) == ("A1", "R1", 10, "55")

    def handler(req):
        return httpx.Response(200, json=ok({"accessToken": "A2", "refreshToken": "R2", "expireAt": 99}))

    c = ItvClient(s, tokens=t, transport=httpx.MockTransport(handler), sleep=lambda x: None)
    c.refresh()
    assert stat.S_IMODE(s.session_path.stat().st_mode) == 0o600
    assert load_tokens(s).access == "A2"  # rotated tokens win while .env is unchanged
    env.write_text("ITV_ACCESS_TOKEN=B1\nITV_REFRESH_TOKEN=Q1\nitv:account-id=55\n")
    assert load_tokens(s).access == "B1"  # a new login pasted into .env wins over the old session


def test_archive_url_and_redaction(settings):
    c = client_for(settings, lambda r: httpx.Response(200, json=ok({})))
    feed = {"files": {"streamUrl": "https://stream2.itv.uz/t/SECRET/e/1796/1007/index.mpd?ip=1.2.3.4&type=live",
                      "timeshiftUrl": "https://stream2.itv.uz/t/SECRET/e/1796/1007/index.mpd?ip=1.2.3.4"
                                      "&start={START_AT}&s={SECONDS}"}}
    url = c.archive_url(feed, 1796151600)
    assert "start=1796151600&s=0&updatedTime=1796000000123" in url
    assert redact(url).startswith("https://stream2.itv.uz/t/<TOKEN>/e/1796/1007/index.mpd?ip=<IP>&start=")
    assert "SECRET" not in redact(c.live_url(feed)) and "1.2.3.4" not in redact(c.live_url(feed))
