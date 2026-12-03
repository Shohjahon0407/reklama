"""iTV.uz API client (see docs/ITV_CONTRACT.md).

Requests are signed the way the itv.uz web player signs them; the account's own tokens from
main_yadro/.env are used. Nothing here touches DRM: manifests are inspected in tv/manifest.py and a
protected stream is never recorded.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import string
import time
from dataclasses import asdict, dataclass
from urllib.parse import urlencode

import httpx
from dotenv import dotenv_values

from tv.settings import Settings

log = logging.getLogger("tv.itv")

BASE_URL = "https://gw.itv.uz/api/v1/"
APP_VERSION = "1.52.1"
# Public constant of the itv.uz web bundle (_app-*.js): x-itv-secure-token = md5(APP_CONST + url + time).
APP_CONST = "J:T<2?HSU6J.e#)Smw~hvANtk([(Uf_+62UtaGcvfkk3ZcK!]G9FV97:V4&cX{@ySdQ/>jZ7P{*_6`4{MgLPV}#gXD,U#B7"
REFRESH_PATH = "user/device/refresh-token"
REFRESH_MARGIN_SEC = 30
_UID_ALPHABET = string.ascii_letters + string.digits + "-_"


class ItvError(RuntimeError):
    pass


class Unauthorized(ItvError):
    """The API said "Unauthorized action": no/expired session, or the tariff does not cover the channel."""

    def __init__(self, message: str, subscription_status: str | None = None):
        super().__init__(message if not subscription_status else f"{message} (subscription_status={subscription_status})")
        self.subscription_status = subscription_status


@dataclass
class Tokens:
    access: str | None
    refresh: str | None
    expire_at: int | None  # Unix seconds
    account_id: str | None
    env_fingerprint: str | None = None  # which .env login these descend from

    def expiring(self, now: float) -> bool:
        return self.expire_at is not None and now > self.expire_at - REFRESH_MARGIN_SEC


def _env_fingerprint(access: str | None, refresh: str | None) -> str:
    return hashlib.sha256(f"{access}\n{refresh}".encode()).hexdigest()[:16]


def load_tokens(settings: Settings) -> Tokens:
    """The newest tokens of the current .env login: door2_data/.itv_session when it descends from the
    .env tokens (they rotate on every refresh), otherwise .env itself (a new login was pasted there)."""
    env = {}
    if settings.env_file and settings.env_file.exists():
        env = dotenv_values(settings.env_file)
    access = os.environ.get("ITV_ACCESS_TOKEN") or env.get("ITV_ACCESS_TOKEN")
    refresh = os.environ.get("ITV_REFRESH_TOKEN") or env.get("ITV_REFRESH_TOKEN")
    expire = env.get("itv:expire-at")
    account = env.get("itv:account-id")
    fp = _env_fingerprint(access, refresh)
    path = settings.session_path
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("env_fingerprint") == fp:
                return Tokens(**{k: saved.get(k) for k in Tokens.__dataclass_fields__})
        except (ValueError, TypeError):
            log.warning("%s is unreadable; starting from .env", path)
    return Tokens(access=access, refresh=refresh, expire_at=int(expire) if expire else None,
                  account_id=account, env_fingerprint=fp)


def save_tokens(settings: Settings, tokens: Tokens) -> None:
    path = settings.session_path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    # Warning: holds live session tokens; created 0600 and never logged.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(asdict(tokens), f)
    os.replace(tmp, path)


def redact(url: str | None) -> str | None:
    """Stream URLs carry the token in the path (/t/<TOKEN>/e/<expiry>/) and the IP in the query."""
    if not url:
        return url
    url = re.sub(r"/t/[^/]+/", "/t/<TOKEN>/", url)
    url = re.sub(r"([?&]ip=)[^&]+", r"\1<IP>", url)
    return re.sub(r"([?&](?:token|access_token|key)=)[^&]+", r"\1<TOKEN>", url)


class ItvClient:
    def __init__(self, settings: Settings, tokens: Tokens | None = None, transport: httpx.BaseTransport | None = None,
                 sleep=time.sleep, clock=time.time, persist: bool = True):
        self.settings = settings
        self.tokens = tokens if tokens is not None else load_tokens(settings)
        self.persist = persist
        self.sleep = sleep
        self.clock = clock
        self.uid = "".join(secrets.choice(_UID_ALPHABET) for _ in range(21))
        self._last_request = 0.0
        self.client = httpx.Client(timeout=settings.http.timeout_sec, transport=transport, follow_redirects=False,
                                   headers={"User-Agent": settings.user_agent, "Origin": "https://itv.uz",
                                            "Referer": "https://itv.uz/", "Accept": "application/json"})

    def close(self) -> None:
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------------ transport

    @staticmethod
    def build_url(path: str, params: dict | None = None) -> str:
        url = BASE_URL + path.lstrip("/")
        if params:
            url += "?" + urlencode([(k, v) for k, v in params.items() if v is not None])
        return url

    def headers(self, url: str, auth: bool) -> dict:
        now_ms = str(int(self.clock() * 1000))
        h = {
            "x-itv-dev-type": "web",
            "x-itv-dev-os": "Linux",
            "x-itv-dev-os-version": "",
            "x-itv-dev-brand": "",
            "x-itv-dev-model": "",
            "x-itv-app-version": APP_VERSION,
            "x-itv-dev-uid": self.uid,
            "x-itv-request-time": now_ms,
            "x-itv-secure-token": hashlib.md5((APP_CONST + url + now_ms).encode()).hexdigest(),
        }
        if auth and self.tokens.access:
            h["Authorization"] = f"Bearer {self.tokens.access}"
            if self.tokens.account_id:
                h["x-itv-id"] = str(self.tokens.account_id)
        return h

    def _throttle(self) -> None:
        wait = self.settings.http.min_interval_sec - (self.clock() - self._last_request)
        if wait > 0:
            self.sleep(wait)
        self._last_request = self.clock()

    def _send(self, method: str, url: str, auth: bool, json_body: dict | None = None) -> dict:
        last: Exception | None = None
        for attempt in range(self.settings.http.max_retries + 1):
            if attempt:
                self.sleep(min(self.settings.http.backoff_base_sec * 2 ** (attempt - 1), 60))
            self._throttle()
            try:
                r = self.client.request(method, url, headers=self.headers(url, auth), json=json_body)
            except httpx.TransportError as e:
                last = e
                continue
            if r.status_code >= 500 or r.status_code == 429:
                last = ItvError(f"HTTP {r.status_code}")
                continue
            if r.status_code in (401, 403):
                raise Unauthorized(f"HTTP {r.status_code}")
            try:
                body = r.json()
            except ValueError:
                raise ItvError(f"HTTP {r.status_code}: not JSON") from None
            return body
        raise ItvError(f"{method} {redact(url)} failed after retries: {last}")

    def request(self, method: str, path: str, params: dict | None = None, json_body: dict | None = None,
                auth: bool = False) -> dict:
        """The response body (`code` 200). Unauthorized after one refresh raises Unauthorized."""
        if auth and self.tokens.refresh and self.tokens.expiring(self.clock()):
            self.refresh()
        url = self.build_url(path, params)
        for refreshed in (False, True):
            try:
                body = self._send(method, url, auth, json_body)
            except Unauthorized:
                if auth and not refreshed and self.tokens.refresh:
                    self.refresh()
                    continue
                raise
            code = body.get("code")
            if code == 200:
                return body
            message = body.get("message") or "error"
            if "unauthorized" in str(message).lower():
                if auth and not refreshed and self.tokens.refresh:
                    self.refresh()
                    continue
                raise Unauthorized(str(message), body.get("subscription_status"))
            raise ItvError(f"{path}: code={code} message={message}")
        raise AssertionError("unreachable")

    def refresh(self) -> None:
        if not self.tokens.refresh:
            raise Unauthorized("no refresh token")
        url = self.build_url(REFRESH_PATH)
        body = self._send("PUT", url, auth=True, json_body={"refreshToken": self.tokens.refresh})
        data = body.get("data") or {}
        if body.get("code") != 200 or not data.get("accessToken") or not data.get("refreshToken"):
            raise Unauthorized(f"token refresh refused: {body.get('message')}")
        self.tokens = Tokens(access=data["accessToken"], refresh=data["refreshToken"],
                             expire_at=int(data["expireAt"]) if data.get("expireAt") else None,
                             account_id=self.tokens.account_id, env_fingerprint=self.tokens.env_fingerprint)
        if self.persist:
            save_tokens(self.settings, self.tokens)
        log.info("itv session refreshed; expires at %s", self.tokens.expire_at)

    # ------------------------------------------------------------------ endpoints

    def me(self) -> dict:
        """Tariff state only; personal fields (name, e-mail, phone) are dropped here."""
        data = self.request("GET", "user/get-me", auth=True).get("data") or {}
        t = data.get("currentTariff") or {}
        return {"tariff": t.get("tariffName"), "active": t.get("isActive"), "ends": t.get("tariffEndDate")}

    def channels(self, category_id: int = 1) -> list[dict]:
        return self.request("GET", "iptv/channels/get-list",
                            {"categoryId": category_id, "itemsPerPage": 0, "moduleId": 1}).get("data") or []

    def epg_days(self, channel_id: int) -> list[dict]:
        return self.request("GET", "iptv/channels/epg/get-days",
                            {"channelId": channel_id, "timeDifference": self.settings.timezone_offset_sec}
                            ).get("data") or []

    def epg_items(self, channel_id: int, day_timestamp: int) -> list[dict]:
        return self.request("GET", "iptv/channels/epg/get-items",
                            {"channelId": channel_id, "timeDifference": self.settings.timezone_offset_sec,
                             "timestamp": day_timestamp}).get("data") or []

    def show(self, channel_id: int, video_format: str = "dash") -> dict:
        """The channel feed: files.streamUrl (live), files.timeshiftUrl (archive template), params."""
        return self.request("GET", "iptv/channels/show", {"channelId": channel_id, "videoFormat": video_format},
                            auth=True).get("data") or {}

    # ------------------------------------------------------------------ manifest URLs (as the player builds them)

    def live_url(self, feed: dict) -> str:
        url = (feed.get("files") or {}).get("streamUrl")
        if not url:
            raise ItvError("feed has no streamUrl")
        return f"{url}&updatedTime={int(self.clock() * 1000)}"

    def archive_url(self, feed: dict, start_at: int, seconds: int = 0) -> str:
        tpl = (feed.get("files") or {}).get("timeshiftUrl")
        if not tpl or "{START_AT}" not in tpl:
            raise ItvError("feed has no timeshiftUrl template (archive not available for this channel)")
        url = tpl.replace("{START_AT}", str(int(start_at))).replace("{SECONDS}", str(int(seconds)))
        return f"{url}&updatedTime={int(self.clock() * 1000)}"


def feed_summary(feed: dict) -> dict:
    """What may be logged or stored about a feed: no token, no IP."""
    files = feed.get("files") or {}
    params = feed.get("params") or {}
    return {"stream_url": redact(files.get("streamUrl")), "timeshift_url": redact(files.get("timeshiftUrl")),
            "has_ad_url": bool(files.get("adUrl")), "timeshift": params.get("isTimeshiftAvailable"),
            "keys": sorted(feed)}
