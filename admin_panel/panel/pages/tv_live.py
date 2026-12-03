"""Watching a TV channel in the panel, about a minute behind real time, next to the ads found in it.

The browser cannot read itv.uz directly (stream URLs carry the account token and are checked against the
Origin), so the panel relays the archive (timeshift) HLS that the recorder also uses:

  /tv/live/{slug}/index.m3u8      the lowest video rendition's media playlist, segment URIs rewritten
  /tv/live/{slug}/seg/<dvr path>  one MPEG-TS segment, fetched from the same upstream base

Channels without an archive (Sevimli, Bolajon) are relayed from their live HLS stream instead; its segments
sit on the same wall-clock grid, without the `dvr-` prefix.

It is not an open proxy: only an enabled channel's own playlist base is ever fetched, and a segment path
must look like the archive's own (`[dvr-]YYYY/MM/DD/HH/MM/SS-NNNNN.ts`). Tokens never reach the browser.
The itv session is the recorder's (main_yadro/.env, door2_data/.itv_session); one more viewer is one more
stream on the account (iTV allows 2 devices).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from panel.data import door2
from panel.deps import settings_of
from panel.web import render

log = logging.getLogger("panel.tv_live")
router = APIRouter(include_in_schema=False)

SEGMENT_RE = re.compile(r"^(?:dvr-)?\d{4}/\d{2}/\d{2}/\d{2}/\d{2}/\d{2}-\d{1,6}\.ts$")
SESSION_MAX_AGE_SEC = 40 * 60  # stream tokens last ~3 h; a fresh feed well before that
START_BEHIND_SEC = 60  # the archive window starts this far behind real time
MAX_SEGMENT_BYTES = 16 * 1024 * 1024
HEADERS = {"Origin": "https://itv.uz", "Referer": "https://itv.uz/"}
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class LiveUnavailable(RuntimeError):
    pass


@dataclass
class Upstream:
    media_url: str  # absolute URL of the chosen media playlist
    created: float


_sessions: dict[str, Upstream] = {}
_lock = threading.Lock()


def _tv():
    """The door2 package (tv_door), imported only when someone watches."""
    try:
        from tv.capture import fetch_manifest
        from tv.itv import ItvClient
        from tv.settings import load_channels, load_settings
    except ImportError as e:  # pragma: no cover - depends on the install
        raise LiveUnavailable(f"tv_door o'rnatilmagan: {e}") from None
    return fetch_manifest, ItvClient, load_channels, load_settings


def channels() -> list[dict]:
    try:
        _, _, load_channels, _ = _tv()
        return [{"slug": c.slug, "title": c.title, "id": c.channel_id} for c in load_channels() if c.enabled]
    except Exception:  # noqa: BLE001 - the page shows "no channel"
        return []


def _open(slug: str) -> Upstream:
    fetch_manifest, ItvClient, load_channels, load_settings = _tv()
    chan = next((c for c in load_channels() if c.enabled and c.slug == slug), None)
    if chan is None:
        raise HTTPException(status_code=404, detail="Kanal topilmadi")
    settings = load_settings()
    try:
        with ItvClient(settings) as client:
            feed = client.show(chan.channel_id)
            if "{START_AT}" in ((feed.get("files") or {}).get("timeshiftUrl") or ""):
                url = client.archive_url(feed, int(time.time()) - START_BEHIND_SEC)
            else:  # no archive: the live HLS stream
                url = client.live_url(client.show(chan.channel_id, video_format="hls"))
        final, text = fetch_manifest(url, settings)
    except Exception as e:  # noqa: BLE001 - itv errors carry no token (redacted by tv.itv)
        raise LiveUnavailable(f"itv.uz: {type(e).__name__}") from None
    if "#EXT-X-STREAM-INF" in text:  # master: the lowest rendition (it carries the Uzbek audio muxed in)
        lines = text.splitlines()
        variants = []
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                bw = re.search(r"BANDWIDTH=(\d+)", line)
                variants.append((int(bw.group(1)) if bw else 0, lines[i + 1].strip()))
        if not variants:
            raise LiveUnavailable("itv.uz: playlistda video yo'q")
        final = urljoin(final, min(variants)[1])
    return Upstream(final, time.time())


def upstream(slug: str, fresh: bool = False) -> Upstream:
    with _lock:
        up = _sessions.get(slug)
        if fresh or up is None or time.time() - up.created > SESSION_MAX_AGE_SEC:
            up = _sessions[slug] = _open(slug)
        return up


def _get(url: str) -> httpx.Response:
    with httpx.Client(timeout=20, follow_redirects=True, headers=HEADERS) as c:
        r = c.get(url)
        r.raise_for_status()
        return r


def rewrite_playlist(text: str, slug: str) -> str:
    """Segment URIs -> our relay; anything that is not a known segment path is dropped with its #EXTINF."""
    out: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            if s.startswith("#EXT-X-KEY") or s.startswith("#EXT-X-MAP"):
                raise LiveUnavailable("himoyalangan oqim (DRM)")
            out.append(line)
            continue
        if SEGMENT_RE.match(s):
            out.append(f"/tv/live/{slug}/seg/{s}")
        elif out and out[-1].startswith("#EXTINF"):
            out.pop()
    return "\n".join(out) + "\n"


@router.get("/tv/live")
def tv_live_page(request: Request, channel: str | None = None):
    chans = channels()
    current = next((c for c in chans if c["slug"] == channel), chans[0] if chans else None)
    settings = settings_of(request)
    return render(request, "tv_live.html", channels=chans, current=current, read_only=settings.read_only,
                  data=door2.overview(settings))


@router.get("/partials/tv-live-feed")
def tv_live_feed(request: Request):
    data = door2.overview(settings_of(request))
    return render(request, "partials/tv_live_feed.html", data=data)


@router.get("/tv/live/{slug}/index.m3u8")
def tv_live_playlist(request: Request, slug: str):
    if settings_of(request).read_only:
        raise HTTPException(status_code=404)
    try:
        for attempt in (0, 1):
            up = upstream(slug, fresh=attempt == 1)
            try:
                text = _get(up.media_url).text
                break
            except httpx.HTTPError:
                if attempt:
                    raise
        body = rewrite_playlist(text, slug)
    except (LiveUnavailable, httpx.HTTPError) as e:
        log.warning("live %s: %s", slug, e if isinstance(e, LiveUnavailable) else type(e).__name__)
        return Response(f"Jonli efir hozir ochilmadi: {e if isinstance(e, LiveUnavailable) else 'itv.uz javob bermadi'}",
                        status_code=502, media_type="text/plain; charset=utf-8", headers=NO_STORE)
    return Response(body, media_type="application/vnd.apple.mpegurl", headers=NO_STORE)


@router.get("/tv/live/{slug}/seg/{path:path}")
def tv_live_segment(request: Request, slug: str, path: str):
    if settings_of(request).read_only or not SEGMENT_RE.match(path):
        raise HTTPException(status_code=404)
    up = _sessions.get(slug)
    if up is None:
        raise HTTPException(status_code=404)
    url = urljoin(up.media_url, path)
    if urlsplit(url).netloc != urlsplit(up.media_url).netloc:
        raise HTTPException(status_code=404)
    try:
        r = _get(url)
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="segment olinmadi") from None
    if len(r.content) > MAX_SEGMENT_BYTES:
        raise HTTPException(status_code=502)
    return Response(r.content, media_type="video/mp2t",
                    headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})
