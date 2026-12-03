"""Near-real-time monitoring of one channel: contiguous archive chunks right behind the live edge.

The iTV archive (timeshift) is the reliable source (the live playlist can loop, see
door2_data_invalid_hlsloop_*), and it moves in real time: a chunk that starts `lag_sec` ago finishes
recording `lag_sec` after its end. Each chunk starts exactly where the previous recording ended (on the
archive's segment grid), so recordings never overlap: an overlap would match itself in the fingerprint
search and look like a repeated spot.

Channels without an archive (no timeshift template in the feed, e.g. Sevimli, Bolajon) are recorded from the
live HLS stream instead ("stream" mode). Its media playlist is a 48 s window on the same wall-clock segment grid,
read by tv.hls segment by segment (never by ffmpeg's HLS demuxer, which loops on these playlists), so chunks
stay contiguous as long as the recorder keeps up; a chunk can only start inside that window.

One recorder thread per channel writes chunks (AdWindow kind="live"); one processor thread turns every finished
chunk into blocks, creatives and items within seconds and refreshes the per-hour ad share. The itv client is
shared under a lock: a token refresh rotates the refresh token, two clients refreshing at once would log each
other out.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tv import capture as cap_mod
from tv import epg, hour_load
from tv.itv import ItvClient, ItvError, Unauthorized, redact
from tv.media import MediaError
from tv.process import Processor
from tv.settings import Settings
from tvdb.models import AdWindow, Capture, Source

log = logging.getLogger("tv.live")

KIND = "live"
EPG_REFRESH_SEC = 6 * 3600
STREAM_LAG_SEC = 6  # stream mode: the live playlist only holds ~48 s
STREAM_MAX_BEHIND_SEC = 30


def has_archive(feed: dict) -> bool:
    return "{START_AT}" in ((feed.get("files") or {}).get("timeshiftUrl") or "")


def orphan_cleanup(Session: sessionmaker, now: datetime | None = None, capture_dir: Path | None = None) -> int:
    """Captures left 'running' by a process that died (the caller holds the single-instance lock, so no
    capture can really be running) become failed; their windows stay pending for a later archive run.
    Their half-written files (<name>.mp4.ts / .part) are removed."""
    now = now or datetime.now(timezone.utc)
    if capture_dir is not None and capture_dir.exists():
        for p in [*capture_dir.glob("*/*/*.mp4.ts"), *capture_dir.glob("*/*/*.part")]:
            p.unlink(missing_ok=True)
    with Session.begin() as s:
        rows = list(s.scalars(select(Capture).where(Capture.status == "running")))
        for c in rows:
            c.status = "failed"
            c.error = "interrupted (process stopped while recording)"
            c.finished_at = now
        return len(rows)


def next_start(Session: sessionmaker, source_id: int, now: datetime, lag_sec: float, max_behind_sec: float) -> datetime:
    """Where the next chunk starts: the end of the last live recording of this channel, unless that is
    missing or too far behind the live edge (then the gap is left to an archive run and we jump ahead)."""
    edge = now - timedelta(seconds=lag_sec)
    with Session() as s:
        last = s.scalars(select(Capture.end_at).join(AdWindow, Capture.window_id == AdWindow.id).where(
            Capture.source_id == source_id, AdWindow.kind == KIND, Capture.status == "ok")
            .order_by(Capture.end_at.desc())).first()
    # The archive is readable ~25 s behind real time, so the last chunk often ends after `edge`: we still
    # continue from it (the fetch simply waits), otherwise the next chunk would overlap the last one.
    if last is None or (edge - last).total_seconds() > max_behind_sec:
        if last is not None:
            log.warning("live: %.0f s behind the live edge; gap %s .. %s not recorded live",
                        (edge - last).total_seconds(), last.isoformat(), edge.isoformat())
        return edge
    return last


def record_chunk(Session: sessionmaker, settings: Settings, client: ItvClient, source: Source, feeds: dict,
                 start: datetime, end: datetime, lock: threading.Lock | None = None) -> Capture:
    """One chunk [start, end), no padding: from the archive when the channel has one, else from the live HLS
    stream (Capture.mode "live"). `feeds[source.id]` = (taken at, feed, has archive). Raises like tv.capture."""
    cap_mod.ensure_space(settings)
    cached = feeds.get(source.id)
    if cached is None or time.monotonic() - cached[0] > cap_mod.FEED_MAX_AGE_SEC:
        with lock or _NOLOCK:
            feed = client.show(source.external_id)
            archive = has_archive(feed)
            if not archive:
                feed = client.show(source.external_id, video_format="hls")
        feeds[source.id] = cached = (time.monotonic(), feed, archive)
    _, feed, archive = cached
    with Session.begin() as s:
        w = s.scalars(select(AdWindow).where(AdWindow.source_id == source.id, AdWindow.start_at == start,
                                             AdWindow.end_at == end, AdWindow.kind == KIND)).first()
        if w is None:
            w = AdWindow(source_id=source.id, start_at=start, end_at=end, kind=KIND, status="pending",
                         note="jonli kuzatuv" if archive else "jonli kuzatuv (efir oqimi)")
            s.add(w)
            s.flush()
        cap = Capture(window_id=w.id, source_id=source.id, start_at=start, end_at=end,
                      mode="archive" if archive else "live", status="running")
        s.add(cap)
        s.flush()
        s.expunge(cap)
    url = client.archive_url(feed, int(start.timestamp())) if archive else client.live_url(feed)
    return cap_mod._record(Session, settings, source, cap, url, None)


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_NOLOCK = _NoLock()


class LiveMonitor:
    def __init__(self, Session: sessionmaker, settings: Settings, sources: Source | list[Source],
                 chunk_min: float = 10, lag_sec: float = 90, max_behind_min: float = 30,
                 process_every_sec: float = 15, stream_lag_sec: float = STREAM_LAG_SEC):
        self.Session = Session
        self.s = settings
        self.sources = list(sources) if isinstance(sources, (list, tuple)) else [sources]
        self.chunk = timedelta(minutes=chunk_min)
        self.lag_sec = lag_sec
        self.stream_lag_sec = stream_lag_sec
        self.max_behind_sec = max_behind_min * 60
        self.process_every_sec = process_every_sec
        self.stop = threading.Event()
        self.wake = threading.Event()  # set when a chunk finishes: process it now
        self.client_lock = threading.Lock()
        self.client: ItvClient | None = None
        self.feeds: dict = {}  # source id -> (taken at, feed, has archive); one recorder per source writes its key

    # ------------------------------------------------------------------ recorder

    def lag_for(self, source: Source) -> float:
        cached = self.feeds.get(source.id)
        return self.lag_sec if cached is None or cached[2] else self.stream_lag_sec

    def record_loop(self, source: Source) -> None:
        name = source.username
        last_epg = 0.0
        failures = 0
        while not self.stop.is_set():
            if time.time() - last_epg > EPG_REFRESH_SEC:
                try:
                    with self.client_lock:
                        epg.sync(self.Session, self.client, source, self.s)
                    last_epg = time.time()
                except ItvError as e:
                    log.warning("live %s EPG: %s", name, redact(str(e)))
            now = datetime.now(timezone.utc)
            stream = self.lag_for(source) == self.stream_lag_sec
            # a live stream cannot go back further than its ~48 s window: start a full chunk at the edge
            start = next_start(self.Session, source.id, now, self.lag_for(source),
                               STREAM_MAX_BEHIND_SEC if stream else self.max_behind_sec)
            end = start + self.chunk
            try:
                cap = record_chunk(self.Session, self.s, self.client, source, self.feeds, start, end,
                                   lock=self.client_lock)
                failures = 0
                log.info("live %s: chunk %s .. %s recorded (%s, %.0f s)", name,
                         cap.start_at.astimezone(self.s.tz).strftime("%H:%M:%S"),
                         cap.end_at.astimezone(self.s.tz).strftime("%H:%M:%S"), cap.mode, cap.duration_sec or 0)
                self.wake.set()
            except cap_mod.DrmBlocked as e:
                log.error("live %s: content protection (%s); this channel stops", name, e)
                return
            except Unauthorized as e:
                log.error("live %s: itv session (%s); log in again and update main_yadro/.env; stopping", name, e)
                self.stop.set()
            except cap_mod.DiskFull as e:
                log.error("live %s: disk: %s; retrying in 5 min", name, e)
                self.stop.wait(300)
            except (MediaError, ItvError) as e:
                failures += 1
                self.feeds.pop(source.id, None)  # a fresh stream token next time
                log.warning("live %s: chunk %s failed (%d in a row): %s", name, start.isoformat(), failures,
                            redact(str(e)))
                self.stop.wait(min(60, 5 * failures))
            except Exception:  # noqa: BLE001 - one channel's bug must not stop the others
                failures += 1
                self.feeds.pop(source.id, None)
                log.exception("live %s: chunk %s failed", name, start.isoformat())
                self.stop.wait(min(120, 10 * failures))

    # ----------------------------------------------------------------- processor

    def process_loop(self) -> None:
        while not self.stop.is_set():
            self.wake.wait(self.process_every_sec)
            self.wake.clear()
            self.process_once()
        self.process_once()  # whatever finished last

    def process_once(self) -> dict | None:
        try:
            stats = Processor(self.Session, self.s).run()
            if stats["captures"] or stats["errors"]:
                hour_load.compute(self.Session, self.s)
                log.info("live: processed %s", stats)
            return stats
        except Exception:  # noqa: BLE001 - the monitor keeps running; the error is logged
            log.exception("live: processing failed")
            return None

    def run(self) -> None:
        n = orphan_cleanup(self.Session, capture_dir=self.s.capture_dir)
        if n:
            log.info("live: %d interrupted capture(s) marked failed", n)
        log.info("live: monitoring %s in %s-minute chunks", ", ".join(s.username for s in self.sources),
                 self.chunk.total_seconds() / 60)
        worker = threading.Thread(target=self.process_loop, name="tv-live-process", daemon=True)
        worker.start()
        with ItvClient(self.s) as client:
            self.client = client
            recorders = [threading.Thread(target=self.record_loop, args=(src,), name=f"tv-live-{src.username}",
                                          daemon=True) for src in self.sources]
            for i, r in enumerate(recorders):
                r.start()
                self.stop.wait(2 if i + 1 < len(recorders) else 0)  # stagger the first feed/EPG requests
            try:
                while any(r.is_alive() for r in recorders) and not self.stop.is_set():
                    self.stop.wait(5)
            except KeyboardInterrupt:
                log.info("live: stopping")
            finally:
                self.stop.set()
                self.wake.set()
                for r in recorders:
                    r.join(timeout=30)
        worker.join(timeout=600)
