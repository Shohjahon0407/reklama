"""Reading an iTV HLS media playlist segment by segment, each segment exactly once.

Warning: ffmpeg's own HLS reader must not be used on these playlists. The iTV (Flussonic) timeshift playlist
is a 12-segment window that moves in real time, but EXT-X-MEDIA-SEQUENCE jumps by ~24 on every reload even
when the window moved by one segment. ffmpeg then treats every listed segment as new and writes the same
44-48 s over and over (a 61 min "recording" of a 6 min loop). Here a segment is identified by its wall-clock
start (EXT-X-PROGRAM-DATE-TIME + EXTINF), never by the sequence number.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin

import httpx

from tv import manifest as mf
from tv.media import MediaError

log = logging.getLogger("tv.hls")

MAX_PLAYLIST_BYTES = 1024 * 1024
MAX_SEGMENT_BYTES = 64 * 1024 * 1024
GAP_TOLERANCE_SEC = 0.5


class Protected(RuntimeError):
    """A reload of the playlist showed content protection."""


@dataclass(frozen=True)
class Segment:
    uri: str
    start: datetime
    duration: float

    @property
    def end(self) -> datetime:
        return self.start + timedelta(seconds=self.duration)


@dataclass
class FetchResult:
    first: datetime | None = None
    until: datetime | None = None
    segments: int = 0
    bytes: int = 0
    gaps: list[tuple[str, float]] = field(default_factory=list)  # (gap start ISO, seconds missing)
    ended: bool = False  # the playlist said EXT-X-ENDLIST before `end`

    @property
    def missing_sec(self) -> float:
        return sum(g for _, g in self.gaps)


def _pdt(value: str) -> datetime:
    return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).astimezone(timezone.utc)


def parse_media_playlist(text: str) -> tuple[list[Segment], bool]:
    """(segments with wall-clock starts, endlist). Segments before the first PROGRAM-DATE-TIME are dropped."""
    segs: list[Segment] = []
    clock: datetime | None = None
    dur: float | None = None
    ended = False
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if ln.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            try:
                clock = _pdt(ln.split(":", 1)[1])
            except ValueError:
                clock = None
        elif ln.startswith("#EXTINF:"):
            try:
                dur = float(ln.split(":", 1)[1].split(",", 1)[0])
            except ValueError:
                dur = None
        elif ln.startswith("#EXT-X-ENDLIST"):
            ended = True
        elif not ln.startswith("#"):
            if clock is not None and dur is not None:
                segs.append(Segment(ln, clock, dur))
                clock = clock + timedelta(seconds=dur)
            dur = None
    return segs, ended


def fetch_range(url: str, start: datetime, end: datetime, out: Path, *, client: httpx.Client, timeout_sec: float,
                poll_sec: float = 2.0, stall_sec: float = 120.0, retries: int = 3,
                clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep
                ) -> FetchResult:
    """Appends every segment overlapping [start, end) to `out` (MPEG-TS) in time order, each once.

    Waits for the moving window to reach `end`. Raises Protected, or MediaError on timeout, a stalled
    playlist or a segment that cannot be downloaded."""
    res = FetchResult()
    deadline = clock() + timeout_sec
    last_progress = clock()
    with out.open("wb") as f:
        while True:
            text, base = _get_playlist(client, url, retries, sleep)
            marks = mf.protection_markers(text)
            if marks:
                raise Protected(", ".join(marks))
            segs, ended = parse_media_playlist(text)
            done = False
            for s in sorted(segs, key=lambda x: x.start):
                if s.end <= start or (res.until is not None and s.start < res.until - timedelta(seconds=GAP_TOLERANCE_SEC)):
                    continue  # before the range, or already written
                if s.start >= end:
                    done = True
                    break
                if res.until is not None:
                    gap = (s.start - res.until).total_seconds()
                    if gap > GAP_TOLERANCE_SEC:
                        res.gaps.append((res.until.isoformat(), gap))
                        log.warning("gap of %.1f s at %s", gap, res.until.isoformat())
                data = _get_segment(client, urljoin(base, s.uri), retries, sleep)
                f.write(data)
                res.bytes += len(data)
                res.segments += 1
                res.first = res.first or s.start
                res.until = s.end
                last_progress = clock()
                if res.until >= end:
                    done = True
                    break
            if done:
                return res
            if ended:
                res.ended = True
                return res
            now = clock()
            if now > deadline:
                raise MediaError(f"hls: timed out after {timeout_sec:.0f}s at {res.until}")
            if now - last_progress > stall_sec:
                raise MediaError(f"hls: no new segment for {stall_sec:.0f}s at {res.until}")
            sleep(poll_sec)


def _get_playlist(client: httpx.Client, url: str, retries: int, sleep) -> tuple[str, str]:
    for attempt in range(retries):
        try:
            r = client.get(url)
            r.raise_for_status()
            if len(r.content) > MAX_PLAYLIST_BYTES:
                raise MediaError(f"hls: playlist too large ({len(r.content)} bytes)")
            return r.text, str(r.url)
        except httpx.HTTPError as e:
            if attempt == retries - 1:
                raise MediaError(f"hls: playlist: {type(e).__name__}") from None
            sleep(2 ** attempt)
    raise AssertionError("unreachable")


def _get_segment(client: httpx.Client, url: str, retries: int, sleep) -> bytes:
    for attempt in range(retries):
        try:
            r = client.get(url)
            r.raise_for_status()
            if len(r.content) > MAX_SEGMENT_BYTES:
                raise MediaError(f"hls: segment too large ({len(r.content)} bytes)")
            return r.content
        except httpx.HTTPError as e:
            if attempt == retries - 1:
                raise MediaError(f"hls: segment: {type(e).__name__}") from None
            sleep(2 ** attempt)
    raise AssertionError("unreachable")
