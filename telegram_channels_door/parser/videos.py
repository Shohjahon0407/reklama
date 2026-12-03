"""Video queue: videos are downloaded after the posts of a cycle are stored, so a slow CDN
transfer never holds up text, image and snapshot collection."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone

from selectolax.lexbor import LexborHTMLParser

from parser import selectors as S
from parser.fetcher import Fetcher
from parser.media import MediaStore
from parser.parse import parse_message
from parser.settings import Settings
from parser.store import RunStats, Store, VideoJob

log = logging.getLogger(__name__)

# CDN links carry a token; once it expires the CDN answers with one of these.
EXPIRED_LINK_STATUSES = {403, 404, 410}


class VideoQueue:
    def __init__(self, settings: Settings, store: Store, fetcher: Fetcher, media: MediaStore):
        self.settings = settings
        self.store = store
        self.fetcher = fetcher
        self.media = media

    async def drain(self, cycle_id: str, budget_sec: float | None = None, include_deferred: bool = False,
                    limit: int | None = None, mode: str = "videos") -> RunStats | None:
        """Downloads queued videos until the queue is empty or the time budget is used up.

        include_deferred also retries deferred videos, up to media.max_mb instead of videos.max_mb.
        """
        statuses = ("queued", "deferred") if include_deferred else ("queued",)
        jobs = deque(self.store.video_jobs(statuses, limit))
        if not jobs:
            return None
        v = self.settings.videos
        max_bytes = self.settings.media.max_bytes if include_deferred else v.max_bytes
        timeout = v.timeout_sec * max(1.0, max_bytes / v.max_bytes)
        deadline = time.monotonic() + budget_sec if budget_sec is not None else None
        total = len(jobs)
        run_id = self.store.start_run(cycle_id, None, mode)
        stats = RunStats()
        counts = {"stored": 0, "deferred": 0, "requeued": 0, "gone": 0}
        stopped_for_disk = False

        async def worker():
            nonlocal stopped_for_disk
            while jobs:
                if deadline is not None and time.monotonic() >= deadline:
                    return
                if not self.media.disk_ok():
                    stopped_for_disk = True
                    return
                job = jobs.popleft()
                try:
                    outcome = await self._one(job, max_bytes, timeout, stats)
                except Exception as e:
                    log.exception("video %s/%s: unexpected failure", job.channel, job.post_id)
                    stats.errors.append({"post": f"{job.channel}/{job.post_id}", "error": repr(e)})
                    continue
                counts[outcome] += 1

        await asyncio.gather(*(worker() for _ in range(self.settings.http.max_concurrency)))
        stats.media_stored = counts["stored"]
        status = "ok" if not stats.errors else "partial"
        self.store.finish_run(run_id, stats, status)
        log.info("video queue: %d of %d handled — stored=%d deferred=%d retry_later=%d; %d left for the next cycle%s",
                 total - len(jobs), total, counts["stored"], counts["deferred"], counts["requeued"],
                 len(jobs), " (stopped: low disk space)" if stopped_for_disk else "")
        return stats

    async def _one(self, job: VideoJob, max_bytes: int, timeout: float, stats: RunStats) -> str:
        r = await self.media.download_file(job.url, "video", max_bytes, timeout)
        if r.status == "failed" and r.http_status in EXPIRED_LINK_STATUSES:
            fresh = await self._fresh_url(job)
            if fresh and fresh != job.url:
                self.store.update_media(job.media_id, original_url=fresh)
                r = await self.media.download_file(fresh, "video", max_bytes, timeout)

        attempts = job.attempts + 1
        now = datetime.now(timezone.utc).isoformat()
        if r.status == "stored":
            ok = self.store.update_media(
                job.media_id, status="stored", local_path=r.local_path, sha256=r.sha256, mime=r.mime,
                size_bytes=r.size_bytes, meta_updates={"downloaded_at": now, "attempts": attempts, "reason": None},
            )
            return "stored" if ok else "gone"
        if r.status == "skipped_unsafe":
            ok = self.store.update_media(job.media_id, status="skipped_unsafe",
                                         meta_updates={"attempts": attempts, "reason": r.error, "checked_at": now})
            return "deferred" if ok else "gone"
        if r.status == "too_large":
            ok = self.store.update_media(
                job.media_id, status="deferred", size_bytes=r.size_bytes, mime=r.mime,
                meta_updates={"attempts": attempts, "reason": f"over {max_bytes // (1024 * 1024)} MB",
                              "checked_at": now},
            )
            return "deferred" if ok else "gone"

        stats.errors.append({"post": f"{job.channel}/{job.post_id}", "error": r.error})
        new_status = job.status if job.status == "deferred" else (
            "deferred" if attempts >= self.settings.videos.max_attempts else "queued")
        ok = self.store.update_media(job.media_id, status=new_status,
                                     meta_updates={"attempts": attempts, "reason": r.error, "checked_at": now})
        if not ok:
            return "gone"
        return "deferred" if new_status == "deferred" else "requeued"

    async def _fresh_url(self, job: VideoJob) -> str | None:
        try:
            html = await self.fetcher.fetch_post_embed(job.channel, job.post_id)
        except Exception as e:
            log.warning("cannot refresh video link for %s/%s: %r", job.channel, job.post_id, e)
            return None
        if not html:
            return None
        node = LexborHTMLParser(html).css_first(S.MESSAGE)
        if node is None:
            return None
        for m in parse_message(node).media:
            if m.type == "video" and m.position == job.position and m.url:
                return m.url
        return None
