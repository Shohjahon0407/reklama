from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from db.models import Source
from parser.entities import extract_entities
from parser.fetcher import FetchError, Fetcher
from parser.channels import COLLECTED_TIERS
from parser.media import MediaStore, StoredMedia
from parser.parse import ParsedChannel, ParsedPost, parse_channel_page
from parser.scans import ScanProgress, ScanQueue
from parser.settings import DepthSettings, Settings
from parser.store import ItemState, PageContext, RunStats, Store, content_hash, quick_sig
from parser.videos import VideoQueue

log = logging.getLogger(__name__)


@dataclass
class Limits:
    max_posts: int
    max_days: int | None
    stop_at_id: int | None  # incremental: stop paging once a page reaches this id

    def cutoff(self, now: datetime) -> datetime | None:
        return now - timedelta(days=self.max_days) if self.max_days else None


class Runner:
    def __init__(self, settings: Settings, store: Store, fetcher: Fetcher, media: MediaStore):
        self.settings = settings
        self.store = store
        self.fetcher = fetcher
        self.media = media
        self.videos = VideoQueue(settings, store, fetcher, media)
        self.progress: ScanProgress | None = None

    def due_sources(self, now: datetime | None = None) -> list[Source]:
        """high: every cycle; control: once its last fetch is older than tiers.control_interval_hours."""
        now = now or datetime.now(timezone.utc)
        hours = self.settings.tiers.control_interval_hours
        interval = timedelta(hours=hours)
        due, waiting = [], 0
        for src in self.store.collected_sources():
            if src.tier == "control" and src.last_fetched_at is not None and now - src.last_fetched_at < interval:
                waiting += 1
                continue
            due.append(src)
        off = [s.username for s in self.store.all_sources() if s.is_active and s.tier not in COLLECTED_TIERS]
        log.info("tiers: high=%d control due=%d (not due, fetched within %gh: %d); off, no requests: %d%s",
                 sum(s.tier == "high" for s in due), sum(s.tier == "control" for s in due), hours, waiting,
                 len(off), f" ({', '.join(off)})" if off else "")
        return due

    async def run_cycle(self, mode: str, sources: list[Source] | None = None,
                        depth: DepthSettings | None = None, *,
                        request_id: str | None = None) -> list[tuple[str, str, RunStats]]:
        cycle_id = request_id or str(uuid.uuid4())
        sources = sources if sources is not None else self.due_sources()
        refused = [s.username for s in sources if s.tier not in COLLECTED_TIERS]
        if refused:
            # Last line of defence: an off (or tier-less) channel never gets a request.
            log.warning("not collecting off-tier channel(s): %s", ", ".join(refused))
            sources = [s for s in sources if s.tier in COLLECTED_TIERS]
        log.info("cycle %s (%s): %d channel(s)", cycle_id[:8], mode, len(sources))
        queue = ScanQueue(self.store.Session)
        if not queue.begin(cycle_id, mode, len(sources)):
            return []
        progress = self.progress = ScanProgress(queue, cycle_id)
        ticker = asyncio.create_task(self._publish_progress(progress))
        results = []
        final = "interrupted"
        try:
            for i, src in enumerate(sources):
                if i:
                    await self.fetcher.pause("channel")
                progress.channel = src.username
                progress.publish()
                try:
                    status, stats = await self.run_channel(src, cycle_id, mode, depth)
                except Exception as e:  # a channel failure must not stop the whole cycle
                    log.exception("@%s: failed before the run could be recorded", src.username)
                    status, stats = "error", RunStats(errors=[{"error": repr(e)}])
                results.append((src.username, status, stats))
                progress.active.clear()
                progress.checked_channels += 1
                progress.failed_channels += status not in ("ok", "skipped")
                progress.publish()
            summary = ", ".join(f"{u}:{st}+{v.new_count}~{v.edited_count}" for u, st, v in results)
            log.info("cycle %s posts done: %s", cycle_id[:8], summary)
            progress.channel = None
            progress.publish()
            final = ("failed" if results and progress.failed_channels == len(results)
                     else "partial" if progress.failed_channels else "done")
            try:
                videos = await self.videos.drain(cycle_id, budget_sec=self.settings.videos.budget_minutes * 60)
                if videos and videos.errors and final == "done":
                    final = "partial"
            except Exception:
                log.exception("video queue failed; queued videos stay for the next cycle")
                if final == "done":
                    final = "partial"
            log.info("cycle %s done", cycle_id[:8])
            return results
        except asyncio.CancelledError:
            final = "interrupted"
            raise
        except Exception:
            final = "failed"
            raise
        finally:
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)
            progress.channel = None
            queue.finish(cycle_id, final, **progress.values())
            self.progress = None

    @staticmethod
    async def _publish_progress(progress: ScanProgress) -> None:
        while True:
            await asyncio.sleep(1)
            try:
                progress.publish()
            except Exception:
                log.exception("could not publish scan progress")

    async def _store_avatar(self, source: Source, channel: ParsedChannel) -> None:
        url = channel.avatar_url
        if not url or (source.avatar_path and url == source.avatar_url):
            return
        try:
            parts = urlsplit(url)
            if (parts.scheme != "https" or not (parts.hostname or "").endswith(".telesco.pe")
                    or parts.username is not None or parts.port not in (None, 443)):
                return
            if not self.settings.media.download or not self.media.disk_ok():
                return
            result = await self.media.download_file(url, "image", 512 * 1024, 3, follow_redirects=False)
            if result.status == "stored" and result.local_path:
                self.store.update_source(source.id, avatar_path=result.local_path, avatar_url=url)
        except Exception:
            log.debug("@%s: avatar unavailable", source.username, exc_info=True)

    def _limits(self, src: Source, mode: str, depth: DepthSettings | None) -> Limits:
        if mode == "backfill":
            d = depth or self.settings.deep_backfill
            return Limits(d.max_posts, d.max_days, stop_at_id=None)
        if src.last_post_id is None:
            d = self.settings.backfill
            return Limits(d.max_posts, d.max_days, stop_at_id=None)
        # Safety cap for a channel that posted a lot since the last run.
        d = self.settings.deep_backfill
        return Limits(d.max_posts, None, stop_at_id=src.last_post_id)

    async def run_channel(self, src: Source, cycle_id: str, mode: str,
                          depth: DepthSettings | None = None) -> tuple[str, RunStats]:
        run_id = self.store.start_run(cycle_id, src, mode)
        stats = RunStats()
        limits = self._limits(src, mode, depth)
        now = datetime.now(timezone.utc)
        cutoff = limits.cutoff(now)
        max_seen = src.last_post_id or 0
        failed_ids: list[int] = []
        seen = 0
        before: int | None = None
        complete = False
        status = "ok"

        try:
            while True:
                if stats.pages_fetched:
                    await self.fetcher.pause("page")
                page = await self.fetcher.fetch_channel_page(src.username, before)
                if page.status != "ok":
                    if stats.pages_fetched == 0:
                        return self._channel_unavailable(src, run_id, stats, page)
                    raise FetchError(f"page before={before}: {page.status} {page.detail or ''}")
                stats.pages_fetched += 1
                parsed = parse_channel_page(page.html)
                if stats.pages_fetched == 1:
                    if parsed.channel.title is None and not parsed.posts:
                        raise FetchError("unexpected page: no channel header and no posts")
                    self.store.update_source_info(src.id, parsed.channel)
                    await self._store_avatar(src, parsed.channel)
                if not parsed.posts:
                    complete = True
                    break

                ctx = PageContext(page=page, username=src.username)
                reached_limit = False
                batch: list[ParsedPost] = []
                for post in sorted(parsed.posts, key=lambda p: p.post_id, reverse=True):
                    if seen >= limits.max_posts or (cutoff and post.posted_at and post.posted_at < cutoff):
                        reached_limit = True
                        break
                    if (limits.stop_at_id is not None and post.max_id <= limits.stop_at_id
                            and self.store.load_item(post.external_ref) is None):
                        # Below the cursor and never stored: it was outside the first run's
                        # window (max_posts / max_days), so the overlap page must not pull it in.
                        continue
                    seen += 1
                    max_seen = max(max_seen, post.max_id)
                    batch.append(post)
                await self.process_page(src, batch, ctx, stats, failed_ids, videos=src.tier == "high")

                if reached_limit:
                    complete = True
                    break
                if limits.stop_at_id is not None and parsed.min_id <= limits.stop_at_id:
                    complete = True
                    break
                next_before = parsed.before or parsed.min_id
                if before is not None and next_before >= before:
                    complete = True  # no progress: Telegram returned the same page again
                    break
                before = next_before
        except FetchError as e:
            log.error("@%s: %s", src.username, e)
            stats.errors.append({"error": str(e), "before": before})
            status = "error"
        except Exception as e:
            log.exception("@%s: unexpected failure", src.username)
            stats.errors.append({"error": repr(e), "before": before})
            status = "error"

        if failed_ids:
            status = "partial" if status == "ok" else status
        fields = {"last_fetched_at": datetime.now(timezone.utc)}
        if complete:
            # Only a finished walk may move the cursor, otherwise older posts would be skipped
            # forever. A failed post keeps the cursor just below it so the next run retries it.
            new_last = min(failed_ids) - 1 if failed_ids else max_seen
            if new_last > 0:
                fields["last_post_id"] = new_last
        if status == "error":
            fields["status"] = "error"
            fields["last_error"] = stats.errors[-1]["error"][:2000]
        self.store.update_source(src.id, **fields)
        self.store.finish_run(run_id, stats, status)
        log.info("@%s: %s pages=%d new=%d edited=%d unchanged=%d media=%d errors=%d",
                 src.username, status, stats.pages_fetched, stats.new_count, stats.edited_count,
                 stats.unchanged_count, stats.media_stored, len(stats.errors))
        return status, stats

    def _channel_unavailable(self, src: Source, run_id: int, stats: RunStats, page) -> tuple[str, RunStats]:
        log.warning("@%s: %s (%s)", src.username, page.status, page.detail)
        fields = {"status": page.status, "last_error": page.detail,
                  "last_fetched_at": datetime.now(timezone.utc)}
        if page.landing and page.landing.title:
            fields["title"] = page.landing.title
        if page.landing and page.landing.subscribers is not None:
            fields["subscribers"] = page.landing.subscribers
        self.store.update_source(src.id, **fields)
        stats.errors.append({"error": page.status, "detail": page.detail})
        # A missing or closed preview is a known state, not a failure of this run.
        run_status = "error" if page.status == "error" else "skipped"
        self.store.finish_run(run_id, stats, run_status)
        return run_status, stats

    async def process_page(self, src: Source, posts: list[ParsedPost], ctx: PageContext,
                           stats: RunStats, failed_ids: list[int], videos: bool = True) -> None:
        # Media of the whole page is fetched concurrently (the fetcher's semaphore keeps it polite);
        # database writes then happen one post at a time, each in its own transaction.
        prepared = await asyncio.gather(*(self._prepare(p, videos) for p in posts), return_exceptions=True)
        for post, prep in zip(posts, prepared):
            try:
                if isinstance(prep, BaseException):
                    raise prep
                outcome = self._write(src, post, ctx, stats, *prep)
            except Exception as e:
                log.error("@%s/%s: failed to store post: %r", src.username, post.post_id, e,
                          exc_info=e)
                failed_ids.append(post.post_id)
                stats.errors.append({"post_id": post.post_id, "error": repr(e)})
            else:
                setattr(stats, f"{outcome}_count", getattr(stats, f"{outcome}_count") + 1)
                if self.progress and outcome == "new":
                    self.progress.new_posts += 1
            finally:
                if self.progress:
                    self.progress.active.discard(post.post_id)
        if self.progress:
            self.progress.publish()

    async def _prepare(self, post: ParsedPost,
                       videos: bool = True) -> tuple[ItemState | None, str, list[StoredMedia] | None]:
        state = self.store.load_item(post.external_ref)
        qsig = quick_sig(post)
        if state is not None and state.quick_sig == qsig:
            return state, qsig, None
        if self.progress:
            self.progress.active.add(post.post_id)
        return state, qsig, await self._store_media(post, videos)

    def _write(self, src: Source, post: ParsedPost, ctx: PageContext, stats: RunStats,
               state: ItemState | None, qsig: str, stored: list[StoredMedia] | None) -> str:
        """Returns new, edited or unchanged."""
        seen_at = ctx.page.captured_at or datetime.now(timezone.utc)
        if stored is None:
            self.store.touch(state, post, seen_at)
            return "unchanged"

        stats.media_stored += sum(1 for s in stored if s.status == "stored")
        chash = content_hash(post, stored)
        entities = extract_entities(post)

        if state is None:
            if self.store.insert_new(src.id, post, stored, entities, chash, ctx):
                return "new"
            state = self.store.load_item(post.external_ref)
        if state.content_hash == chash:
            # Same files behind new CDN links: remember the new links, nothing was edited.
            self.store.touch(state, post, seen_at, new_quick_sig=qsig)
            return "unchanged"
        self.store.record_edit(state, post, stored, entities, chash, ctx)
        log.info("@%s/%s: edit detected", src.username, post.post_id)
        return "edited"

    async def _store_media(self, post: ParsedPost, videos: bool = True) -> list[StoredMedia]:
        return list(await asyncio.gather(*(self.media.store(m, videos) for m in post.media)))
