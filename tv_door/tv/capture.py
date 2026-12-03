"""Recording a window from the iTV archive (timeshift) or the live stream, lowest rendition, stream copy."""

from __future__ import annotations

import logging
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import httpx
from sqlalchemy.orm import sessionmaker

from tv import hls
from tv import manifest as mf
from tv.itv import ItvClient, redact
from tv.media import MediaError, probe, run
from tv.settings import Settings
from tvdb.models import AdWindow, Capture, Source

log = logging.getLogger("tv.capture")

MAX_MANIFEST_BYTES = 5 * 1024 * 1024
MAX_WINDOW_ATTEMPTS = 3
FEED_MAX_AGE_SEC = 3600  # stream URLs carry a token valid ~3 h; a fresh feed is taken well before that


class DrmBlocked(RuntimeError):
    """The manifest shows content protection: nothing more is recorded in this run."""


class DiskFull(RuntimeError):
    pass


def fetch_manifest(url: str, settings: Settings, transport: httpx.BaseTransport | None = None) -> tuple[str, str]:
    """(final URL after redirects, manifest text)."""
    with httpx.Client(timeout=settings.http.timeout_sec, transport=transport, follow_redirects=True,
                      headers={"User-Agent": settings.user_agent, "Origin": "https://itv.uz",
                               "Referer": "https://itv.uz/"}) as c:
        r = c.get(url)
        r.raise_for_status()
        if len(r.content) > MAX_MANIFEST_BYTES:
            raise MediaError(f"manifest too large ({len(r.content)} bytes)")
        return str(r.url), r.text


def input_plan(url: str, text: str, settings: Settings) -> tuple[mf.ManifestInfo, str, list[str], dict]:
    """(info, input URL, ffmpeg input options + -map args, rendition summary). Raises DrmBlocked.

    iTV archive (timeshift) is a live-style HLS window that starts at START_AT and moves in real time; its
    video variants (tracks-v<N>a1) carry the Uzbek audio muxed in. For HLS the URL is the media playlist."""
    info = mf.inspect(text)
    if info.protected:
        raise DrmBlocked(", ".join(info.protection))
    video, audio = mf.choose(info, settings.capture.max_height, settings.capture.audio_langs)
    chosen = {"format": info.format, "type": info.type,
              "video": [video.width, video.height, video.bandwidth] if video else None,
              "audio": [audio.lang, audio.bandwidth] if audio else None}
    if info.format == "hls":
        # Read by tv.hls (never by ffmpeg's HLS demuxer, see there); the maps apply to the remux.
        uris = [ln.strip() for ln in _after_stream_inf(text)]
        maps = ["-map", "0:v:0?", "-map", "0:a:0?"]
        if video is not None and video.index < len(uris):
            return info, urljoin(url, uris[video.index]), maps, chosen
        return info, url, maps, chosen
    maps = []
    maps += ["-map", f"0:v:{video.index}"] if video else ["-map", "0:v:0?"]
    maps += ["-map", f"0:a:{audio.index}"] if audio else ["-map", "0:a:0?"]
    return info, url, maps, chosen


def split_input_args(args: list[str]) -> tuple[list[str], list[str]]:
    """input_plan's list -> (options that go before -i, -map options that go after)."""
    pre, post, i = [], [], 0
    while i < len(args):
        target = post if args[i] == "-map" else pre
        target += args[i:i + 2]
        i += 2
    return pre, post


_PDT = re.compile(r"#EXT-X-PROGRAM-DATE-TIME:(\S+)")


def first_programme_time(url: str, settings: Settings, transport: httpx.BaseTransport | None = None) -> datetime | None:
    """Wall clock of the first segment of an HLS media playlist (EXT-X-PROGRAM-DATE-TIME)."""
    try:
        _, text = fetch_manifest(url, settings, transport)
    except (httpx.HTTPError, MediaError):
        return None
    m = _PDT.search(text)
    if not m:
        return None
    try:
        return datetime.fromisoformat(m.group(1).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _after_stream_inf(text: str):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
            yield lines[i + 1]


def _out_path(settings: Settings, source: Source, start: datetime, cap_id: int) -> Path:
    local = start.astimezone(settings.tz)
    return settings.capture_dir / source.username / local.strftime("%Y-%m-%d") / f"{local:%H%M%S}-{cap_id}.mp4"


def ensure_space(settings: Settings) -> None:
    free = shutil.disk_usage(settings.data_dir).free
    if free < settings.capture.min_free_bytes:
        raise DiskFull(f"{free / 1024 ** 3:.1f} GB free < {settings.capture.min_free_gb} GB")


def _record(Session: sessionmaker, settings: Settings, source: Source, cap: Capture, url: str,
            transport: httpx.BaseTransport | None) -> Capture:
    """Shared tail of archive and live recording; `cap` is already stored (status running)."""
    seconds = (cap.end_at - cap.start_at).total_seconds()
    try:
        final_url, text = fetch_manifest(url, settings, transport)
    except (httpx.HTTPError, MediaError) as e:
        _finish(Session, cap.id, status="failed", error=f"manifest: {redact(str(e))}")
        raise MediaError(f"manifest: {redact(str(e))}") from None
    try:
        info, in_url, maps, chosen = input_plan(final_url, text, settings)
    except DrmBlocked as e:
        _finish(Session, cap.id, status="drm_blocked", error=f"protection: {e}")
        raise
    out = _out_path(settings, source, cap.start_at, cap.id)
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(out.name + ".part")
    timeout = seconds * settings.capture.timeout_factor + 60
    log.info("%s: recording %s .. %s (%s, %s %s) from %s", source.username, cap.start_at.isoformat(),
             cap.end_at.isoformat(), cap.mode, info.format, info.type, redact(in_url))
    pre, post = split_input_args(maps)
    try:
        if info.format == "hls":
            fetched = _fetch_hls(Session, settings, cap, in_url, part, timeout, transport)
            chosen["segments"], chosen["missing_sec"] = fetched.segments, round(fetched.missing_sec, 1)
            run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(part.with_suffix(".ts")), *post,
                 "-c", "copy", "-f", "mp4", str(part)], timeout)
            part.with_suffix(".ts").unlink(missing_ok=True)
        else:
            run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *pre, "-i", in_url, *post,
                 "-t", f"{seconds:.1f}", "-c", "copy", "-f", "mp4", str(part)], timeout)
        part.replace(out)
        meta = probe(out)
    except hls.Protected as e:
        part.unlink(missing_ok=True)
        part.with_suffix(".ts").unlink(missing_ok=True)
        _finish(Session, cap.id, status="drm_blocked", error=f"protection: {e}")
        raise DrmBlocked(str(e)) from None
    except MediaError as e:
        part.unlink(missing_ok=True)
        part.with_suffix(".ts").unlink(missing_ok=True)
        _finish(Session, cap.id, status="failed", error=str(e))
        raise
    if not meta["has_audio"]:
        _finish(Session, cap.id, status="failed", error="recording has no audio")
        out.unlink(missing_ok=True)
        raise MediaError("recording has no audio")
    _finish(Session, cap.id, status="ok", path=str(out.relative_to(settings.data_dir)), size=meta["size"],
            duration=meta["duration"], rendition=chosen)
    with Session() as s:
        row = s.get(Capture, cap.id)
        s.expunge(row)
        return row


def fetch_clip(url: str, start: datetime, seconds: float, out: Path, settings: Settings,
               transport: httpx.BaseTransport | None = None) -> hls.FetchResult:
    """[start, start+seconds) of an HLS media playlist -> mp4 `out` (used by `check --record-test`)."""
    ts = out.with_suffix(".ts")
    with httpx.Client(timeout=settings.http.timeout_sec, transport=transport, follow_redirects=True,
                      headers={"User-Agent": settings.user_agent, "Origin": "https://itv.uz",
                               "Referer": "https://itv.uz/"}) as c:
        res = hls.fetch_range(url, start, start + timedelta(seconds=seconds), ts, client=c,
                              timeout_sec=seconds * settings.capture.timeout_factor + 60)
    try:
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(ts), "-map", "0:v:0?", "-map", "0:a:0?",
             "-c", "copy", "-f", "mp4", str(out)], seconds + 120)
    finally:
        ts.unlink(missing_ok=True)
    return res


def _fetch_hls(Session: sessionmaker, settings: Settings, cap: Capture, url: str, part: Path, timeout: float,
               transport: httpx.BaseTransport | None) -> hls.FetchResult:
    """Segments of [cap.start_at, cap.end_at) into <part>.ts; cap's times become those of the segments."""
    with httpx.Client(timeout=settings.http.timeout_sec, transport=transport, follow_redirects=True,
                      headers={"User-Agent": settings.user_agent, "Origin": "https://itv.uz",
                               "Referer": "https://itv.uz/"}) as c:
        res = hls.fetch_range(url, cap.start_at, cap.end_at, part.with_suffix(".ts"), client=c, timeout_sec=timeout)
    if not res.segments:
        raise MediaError("hls: no segment in the requested range")
    if res.gaps:
        log.warning("capture %s: %d gap(s), %.0f s missing", cap.id, len(res.gaps), res.missing_sec)
    with Session.begin() as s:  # the archive answers on its own 4 s segment grid
        row = s.get(Capture, cap.id)
        row.start_at, row.end_at = res.first, res.until
    cap.start_at, cap.end_at = res.first, res.until
    return res


def _finish(Session: sessionmaker, cap_id: int, status: str, error: str | None = None, path: str | None = None,
            size: int | None = None, duration: float | None = None, rendition: dict | None = None) -> None:
    with Session.begin() as s:
        cap = s.get(Capture, cap_id)
        cap.status = status
        cap.error = error
        cap.finished_at = datetime.now(timezone.utc)
        if path:
            cap.path = path
            cap.size_bytes = size
            cap.duration_sec = duration
        if rendition is not None:
            cap.rendition = rendition
        if cap.window_id:
            w = s.get(AdWindow, cap.window_id)
            if status == "ok":
                w.status = "captured"
                w.last_error = None
            elif status == "drm_blocked":
                w.status = "drm_blocked"
                w.last_error = error
            else:
                w.attempts += 1
                w.last_error = error
                if w.attempts >= MAX_WINDOW_ATTEMPTS:
                    w.status = "failed"


def record_window(Session: sessionmaker, settings: Settings, client: ItvClient, window: AdWindow, source: Source,
                  feeds: dict[int, dict], transport: httpx.BaseTransport | None = None) -> Capture:
    """Records window +- capture_pad from the archive. Raises DrmBlocked / DiskFull / MediaError."""
    ensure_space(settings)
    pad = timedelta(seconds=settings.windows.capture_pad_sec)
    start, end = window.start_at - pad, window.end_at + pad
    cached = feeds.get(source.id)
    if cached is None or time.monotonic() - cached[0] > FEED_MAX_AGE_SEC:
        feeds[source.id] = cached = (time.monotonic(), client.show(source.external_id))
    url = client.archive_url(cached[1], int(start.timestamp()))
    with Session.begin() as s:
        cap = Capture(window_id=window.id, source_id=source.id, start_at=start, end_at=end, mode="archive",
                      status="running")
        s.add(cap)
        s.flush()
        s.expunge(cap)
    return _record(Session, settings, source, cap, url, transport)


def record_live(Session: sessionmaker, settings: Settings, client: ItvClient, source: Source, minutes: float,
                transport: httpx.BaseTransport | None = None) -> Capture:
    ensure_space(settings)
    feed = client.show(source.external_id)
    start = datetime.now(timezone.utc)
    with Session.begin() as s:
        cap = Capture(window_id=None, source_id=source.id, start_at=start, end_at=start + timedelta(minutes=minutes),
                      mode="live", status="running")
        s.add(cap)
        s.flush()
        s.expunge(cap)
    return _record(Session, settings, source, cap, client.live_url(feed), transport)
