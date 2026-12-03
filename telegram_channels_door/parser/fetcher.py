from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from parser.parse import ChannelLanding, parse_landing_page
from parser.safety import check_head, is_blocked_mime, is_blocked_name
from parser.settings import Settings

log = logging.getLogger(__name__)

BASE = "https://t.me"
RETRY_STATUSES = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


class FetchError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ChannelPage:
    status: str  # ok, preview_disabled, not_found, error
    url: str
    html: str | None = None
    raw: bytes | None = None
    captured_at: datetime | None = None
    landing: ChannelLanding | None = None
    detail: str | None = None

    @property
    def sha256(self) -> str | None:
        return hashlib.sha256(self.raw).hexdigest() if self.raw is not None else None


@dataclass
class Download:
    status: str  # ok, too_large, unsafe
    tmp_path: Path | None
    sha256: str | None
    size_bytes: int | None
    content_type: str | None
    reason: str | None = None


class Fetcher:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None,
                 sleep=asyncio.sleep, rng: random.Random | None = None):
        self.settings = settings
        self._own_client = client is None
        self.client = client or httpx.AsyncClient(
            headers={
                "User-Agent": settings.user_agent,
                # Labels we parse ("edited", "subscribers") are localized by Telegram.
                "Accept-Language": "en-US,en;q=0.8",
            },
            timeout=httpx.Timeout(settings.http.timeout_sec),
            follow_redirects=False,
        )
        self._sem = asyncio.Semaphore(settings.http.max_concurrency)
        self._sleep = sleep
        self._rng = rng or random.Random()

    async def aclose(self) -> None:
        if self._own_client:
            await self.client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def pause(self, kind: str) -> None:
        lo, hi = (self.settings.delays.between_channels_sec if kind == "channel"
                  else self.settings.delays.between_pages_sec)
        await self._sleep(self._rng.uniform(lo, hi))

    def _backoff(self, attempt: int, response: httpx.Response | None) -> float:
        h = self.settings.http
        delay = min(h.backoff_max_sec, h.backoff_base_sec * (2 ** attempt))
        delay += self._rng.uniform(0, delay / 4)
        if response is not None:
            retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
            if retry_after is not None:
                delay = max(delay, min(retry_after, h.backoff_max_sec))
        return delay

    async def get(self, url: str, *, follow_redirects: bool = False) -> httpx.Response:
        retries = self.settings.http.max_retries
        for attempt in range(retries + 1):
            response = None
            try:
                async with self._sem:
                    response = await self.client.get(url, follow_redirects=follow_redirects)
                if response.status_code not in RETRY_STATUSES:
                    return response
                reason = f"HTTP {response.status_code}"
            except httpx.TransportError as e:
                reason = f"{type(e).__name__}: {e}"
            if attempt == retries:
                raise FetchError(f"{url}: giving up after {retries + 1} attempts ({reason})")
            delay = self._backoff(attempt, response)
            log.warning("%s: %s, retrying in %.1fs", url, reason, delay)
            await self._sleep(delay)
        raise AssertionError("unreachable")

    async def fetch_channel_page(self, username: str, before: int | None = None) -> ChannelPage:
        url = f"{BASE}/s/{username}" + (f"?before={before}" if before else "")
        resp = await self.get(url)
        if resp.status_code == 200:
            return ChannelPage("ok", url, html=resp.text, raw=resp.content,
                               captured_at=datetime.now(timezone.utc))
        if resp.is_redirect:
            # t.me/s/<name> redirects to t.me/<name> both for missing names and for channels whose
            # owner turned the web preview off; the landing page tells them apart.
            return await self._classify_redirect(username, url)
        if resp.status_code == 404:
            return ChannelPage("not_found", url, detail="HTTP 404")
        return ChannelPage("error", url, detail=f"HTTP {resp.status_code}")

    async def _classify_redirect(self, username: str, url: str) -> ChannelPage:
        landing_url = f"{BASE}/{username}"
        resp = await self.get(landing_url, follow_redirects=True)
        if resp.status_code != 200:
            return ChannelPage("error", url, detail=f"landing page HTTP {resp.status_code}")
        landing = parse_landing_page(resp.text)
        if landing.kind == "channel":
            return ChannelPage("preview_disabled", url, landing=landing,
                               detail="channel exists but its web preview is disabled")
        if landing.kind == "missing":
            return ChannelPage("not_found", url, landing=landing, detail="no such public username")
        return ChannelPage("not_found", url, landing=landing,
                           detail=f"not a public channel ({landing.kind}); only channels are collected")

    async def fetch_post_embed(self, channel: str, post_id: int) -> str | None:
        """Single-post page; used to get a fresh CDN link once a stored one has expired."""
        resp = await self.get(f"{BASE}/{channel}/{post_id}?embed=1&mode=tme")
        return resp.text if resp.status_code == 200 else None

    async def download(self, url: str, tmp_dir: Path, max_bytes: int, expect: str | None = None, *,
                       follow_redirects: bool = True) -> Download:
        """Streams url into tmp_dir while hashing. Stops early once max_bytes is exceeded.

        expect ("image", "video", "audio"): the first bytes must look like that kind of media.
        Installers and archives are refused by URL, by declared type and by their first bytes,
        before anything is written to disk.
        """
        if is_blocked_name(url):
            return Download("unsafe", None, None, None, None, "refused: blocked file extension in URL")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        retries = self.settings.http.max_retries
        for attempt in range(retries + 1):
            response = None
            try:
                async with self._sem:
                    async with self.client.stream("GET", url, follow_redirects=follow_redirects) as response:
                        if response.status_code == 200:
                            return await _consume(response, tmp_dir, max_bytes, expect)
                        reason = f"HTTP {response.status_code}"
                        if response.status_code not in RETRY_STATUSES:
                            raise FetchError(f"{_short(url)}: {reason}", response.status_code)
            except httpx.TransportError as e:
                reason = f"{type(e).__name__}: {e}"
            if attempt == retries:
                raise FetchError(f"{url}: giving up after {retries + 1} attempts ({reason})")
            delay = self._backoff(attempt, response)
            log.warning("media %s: %s, retrying in %.1fs", _short(url), reason, delay)
            await self._sleep(delay)
        raise AssertionError("unreachable")


async def _consume(response: httpx.Response, tmp_dir: Path, max_bytes: int, expect: str | None) -> Download:
    ctype = (response.headers.get("Content-Type") or "").split(";")[0].strip() or None
    if is_blocked_mime(ctype):
        return Download("unsafe", None, None, None, ctype, f"refused: content type {ctype}")
    length = response.headers.get("Content-Length")
    if length and length.isdigit() and int(length) > max_bytes:
        return Download("too_large", None, None, int(length), ctype)
    chunks = response.aiter_bytes(64 * 1024).__aiter__()
    head_chunks: list[bytes] = []
    head = b""
    while len(head) < 64:
        try:
            chunk = await chunks.__anext__()
        except StopAsyncIteration:
            break
        head_chunks.append(chunk)
        head += chunk
    reason = check_head(head[:64], expect)
    if reason:
        return Download("unsafe", None, None, None, ctype, reason)
    tmp = tmp_dir / f"{uuid.uuid4().hex}.part"
    h = hashlib.sha256()
    size = 0
    try:
        with tmp.open("wb") as f:
            for chunk in head_chunks:
                size += len(chunk)
                if size > max_bytes:
                    break
                h.update(chunk)
                f.write(chunk)
            if size <= max_bytes:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > max_bytes:
                        break
                    h.update(chunk)
                    f.write(chunk)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if size > max_bytes:
        tmp.unlink(missing_ok=True)
        return Download("too_large", None, None, None, ctype)
    return Download("ok", tmp, h.hexdigest(), size, ctype)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        return float(value.strip())
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())


def _short(url: str) -> str:
    return url.split("?")[0][-60:]
