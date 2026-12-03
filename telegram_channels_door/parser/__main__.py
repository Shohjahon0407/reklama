"""CLI: python -m parser {run-once,daemon,backfill,add-channel,set-tier,purge-media,fetch-media,status,
reparse-entities,check-deleted}"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import getpass
import logging
import signal
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import func, select

from db.models import FetchRun, Item, Media, Snapshot, Source
from db.session import make_engine, make_session_factory, upgrade_db
from main_yadro.readers.core import core_db_path, risky_items
from parser.channels import COLLECTED_TIERS, TIERS, ChannelConfigError, load_channels, normalize_username
from parser.deleted import check_deleted
from parser.fetcher import Fetcher
from parser.logging_setup import setup_logging
from parser.manage import add_channel, purge_media_report, set_tier
from parser.media import MediaStore
from parser.runner import Runner
from parser.scans import ScanQueue
from parser.settings import DepthSettings, Settings, load_settings
from parser.store import Store

log = logging.getLogger("parser")


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def single_instance(settings: Settings):
    """One collecting process per data dir, so two runs never write the same posts at once."""
    path = settings.data_dir / ".parser.lock"
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"another parser process holds {path}") from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


class App:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.ensure_dirs()
        upgrade_db(settings.db_url)
        self.engine = make_engine(settings.db_url)
        self.store = Store(make_session_factory(self.engine), settings.data_dir)

    def sync_channels(self) -> None:
        self.store.sync_sources(load_channels(self.settings.channels_path))

    async def runner(self) -> tuple[Runner, Fetcher]:
        fetcher = Fetcher(self.settings)
        media = MediaStore(self.settings.data_dir, fetcher, self.settings.media, self.settings.videos)
        media.cleanup_tmp()
        return Runner(self.settings, self.store, fetcher, media), fetcher


async def cmd_run_once(app: App, mode: str = "run-once") -> int:
    app.sync_channels()
    runner, fetcher = await app.runner()
    async with fetcher:
        results = await runner.run_cycle(mode)
    return 0 if all(st in ("ok", "skipped") for _, st, _ in results) else 1


async def cmd_manual_scan(app: App, request_id: str) -> int:
    queue = ScanQueue(app.store.Session)
    try:
        app.sync_channels()
        runner, fetcher = await app.runner()
        async with fetcher:
            results = await runner.run_cycle("manual", sources=app.store.collected_sources(), request_id=request_id)
        return 0 if all(st in ("ok", "skipped") for _, st, _ in results) else 1
    except BaseException:
        queue.fail_pending(request_id)
        raise


async def cmd_daemon(app: App, interval_minutes: float) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("daemon started, interval %.1f min", interval_minutes)
    queue = ScanQueue(app.store.Session)
    next_cycle = time.monotonic()
    while not stop.is_set():
        try:
            pending = queue.pending()
            remaining = next_cycle - time.monotonic()
            if not pending and remaining > 0:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=min(remaining, 2.0))
                except TimeoutError:
                    pass
                continue
            if pending:
                cycle = asyncio.create_task(cmd_manual_scan(app, pending))
            else:
                next_cycle = time.monotonic() + interval_minutes * 60
                cycle = asyncio.create_task(cmd_run_once(app, mode="daemon"))
            stopper = asyncio.create_task(stop.wait())
            await asyncio.wait({cycle, stopper}, return_when=asyncio.FIRST_COMPLETED)
            stopper.cancel()
            if not cycle.done():
                log.info("stop requested, cancelling the running cycle")
                cycle.cancel()
                await asyncio.gather(cycle, return_exceptions=True)
                app.store.abort_stale_runs()
                break
            cycle.result()
        except Exception:
            log.exception("cycle failed; the daemon keeps running")
            try:
                await asyncio.wait_for(stop.wait(), timeout=2.0)
            except TimeoutError:
                pass
    log.info("daemon stopped")
    return 0


def cmd_scan_queued(app: App, request_id: str) -> int:
    """Pick up a panel request when a daemon is unavailable or another CLI command owns the lock."""
    queue = ScanQueue(app.store.Session)
    while queue.pending() == request_id:
        try:
            with single_instance(app.settings):
                queue.interrupt_running()
                app.store.abort_stale_runs()
                if queue.pending() == request_id:
                    try:
                        return asyncio.run(cmd_manual_scan(app, request_id))
                    finally:
                        app.store.abort_stale_runs()
                return 0
        except AlreadyRunning:
            time.sleep(2)
    return 0


async def cmd_backfill(app: App, username: str, max_posts: int | None, days: int | None) -> int:
    app.sync_channels()
    src = app.store.get_source(username)
    if src is None:
        print(f"@{username} is not in the watch list; add it first: "
              f"python -m parser add-channel {username} --tier <high|control|off>", file=sys.stderr)
        return 2
    if src.tier not in COLLECTED_TIERS:
        print(f"@{username} is tier {src.tier or 'off'}: off channels get no requests at all. "
              f"Set a tier first: python -m parser set-tier {username} <high|control>", file=sys.stderr)
        return 2
    deep = app.settings.deep_backfill
    depth = DepthSettings(max_posts=max_posts or deep.max_posts,
                          max_days=days if days is not None else deep.max_days)
    runner, fetcher = await app.runner()
    async with fetcher:
        results = await runner.run_cycle("backfill", sources=[src], depth=depth)
    return 0 if results and results[0][1] in ("ok", "skipped") else 1


async def cmd_fetch_media(app: App, include_deferred: bool, limit: int | None) -> int:
    runner, fetcher = await app.runner()
    async with fetcher:
        stats = await runner.videos.drain(str(uuid.uuid4()), budget_sec=None, include_deferred=include_deferred,
                                          limit=limit, mode="fetch-media")
    if stats is None:
        print("nothing to download")
    return 0


async def cmd_add_channel(app: App, username: str, category: str | None, added_by: str | None,
                          probe: bool, tier: str) -> int:
    res = await add_channel(app.settings, app.store, username, category,
                            added_by or f"cli:{getpass.getuser()}", probe=probe, tier=tier)
    if res.probe_status:
        print(f"@{username}: {res.probe_status}" + (f" ({res.probe_detail})" if res.probe_detail else ""))
    if not res.ok:
        print(f"not added: {res.message}")
        return 2 if res.reason in ("invalid", "invalid_category", "invalid_tier", "private_link") else 1
    if res.reactivated:
        print(f"@{username} was inactive in {app.settings.channels_path}; switched back on")
    print(res.message)
    return 0


def cmd_set_tier(app: App, username: str, tier: str) -> int:
    try:
        res = set_tier(app.settings, app.store, username, tier)
    except ChannelConfigError as e:
        print(f"tier not changed: {e}", file=sys.stderr)
        return 2
    if res.changed:
        print(f"@{res.username}: tier {res.old_tier} -> {res.tier} (channels.yaml and door1.db; "
              f"the daemon applies it at its next cycle; logged to {app.settings.actions_log})")
    else:
        print(f"@{res.username}: already tier {res.tier}")
    return 0


def cmd_purge_media(app: App, tier: str, videos_only: bool, dry_run: bool) -> int:
    if not dry_run:
        print("deletion is not enabled: door 1 never deletes collected media. "
              "Run with --dry-run to see how much space it would free.", file=sys.stderr)
        return 2
    r = purge_media_report(app.settings, app.store, tier, videos_only)
    what = "video files" if videos_only else "media files"
    print(f"dry run, nothing deleted: stored {what} of tier-{tier} channels")
    for u in r.channels:
        print(f"  {u.username:24} {u.files:>7} file(s) {_mb(u.bytes):>12}")
    print(f"would free: {r.files} file(s), {_mb(r.bytes)} ({r.bytes} bytes)")
    if r.shared_files:
        print(f"kept anyway: {r.shared_files} file(s), {_mb(r.shared_bytes)} also used by channels of another tier")
    if r.missing_files:
        print(f"{r.missing_files} file(s) recorded as stored are not on disk")
    return 0


def _mb(n: int) -> str:
    return f"{n / 1024 ** 2:.1f} MB"


def cmd_status(app: App) -> int:
    with app.store.Session() as s:
        print(f"data dir: {app.settings.data_dir}")
        counts = {
            "sources": s.scalar(select(func.count()).select_from(Source)),
            "items": s.scalar(select(func.count()).select_from(Item)),
            "media": s.scalar(select(func.count()).select_from(Media)),
            "snapshots": s.scalar(select(func.count()).select_from(Snapshot)),
            "fetch_runs": s.scalar(select(func.count()).select_from(FetchRun)),
        }
        print("  ".join(f"{k}={v}" for k, v in counts.items()))
        print(f"{'username':24} {'tier':7} {'active':6} {'status':16} {'subs':>9} {'last_post':>9} {'items':>6}"
              "  last fetched")
        rows = s.execute(
            select(Source, func.count(Item.id)).outerjoin(Item, Item.source_id == Source.id)
            .group_by(Source.id).order_by(Source.id)
        ).all()
        for src, n in rows:
            fetched = src.last_fetched_at.strftime("%Y-%m-%d %H:%M") if src.last_fetched_at else "-"
            print(f"{src.username:24} {src.tier or 'off':7} {str(src.is_active):6} {src.status:16} {src.subscribers or '-':>9} "
                  f"{src.last_post_id or '-':>9} {n:>6}  {fetched}")
    return 0


async def cmd_check_deleted(app: App, levels: list[str], limit: int | None, force: bool,
                            fetcher: Fetcher | None = None, sleep=asyncio.sleep) -> int:
    """Looks up the posts the core rated `levels` (core.db, read-only); exit 1 if some could not be told."""
    try:
        risky = risky_items(tuple(levels))
    except sqlite3.Error as e:
        print(f"cannot read {core_db_path()}: {e}", file=sys.stderr)
        return 1
    if not risky:
        print(f"no posts rated {'/'.join(levels)} in {core_db_path()}")
        return 0
    cfg = app.settings.deleted
    if limit and limit > cfg.max_per_run:
        print(f"--limit {limit} capped at deleted.max_per_run = {cfg.max_per_run}")
    own = fetcher is None
    fetcher = fetcher or Fetcher(app.settings)
    try:
        s = await check_deleted(app.settings, app.store.Session, fetcher, risky, force=force, limit=limit,
                                sleep=sleep)
    finally:
        if own:
            await fetcher.aclose()
    print(f"checked={s.checked} deleted={s.deleted} (newly marked {s.newly_deleted}) exists={s.exists} "
          f"unknown={s.unknown} channel_missing={s.channel_missing} "
          f"skipped={s.skipped} (checked within {cfg.recheck_hours:g} h) requests={s.requests}"
          + (f" left_for_next_run={s.left_for_next_run}" if s.left_for_next_run else "")
          + (f" not_in_door={s.not_in_door}" if s.not_in_door else "")
          + (f" off_tier={s.off_tier} (not looked up)" if s.off_tier else ""))
    if s.stopped:
        print(f"stopped early: {s.stopped}; the rest waits for the next run")
    if s.back:
        print(f"{s.back} post(s) marked deleted earlier are on the channel again (deleted_at kept, see the log)")
    for cand, status, detail in s.results:
        if status != "exists":
            print(f"  {status:15} {cand.ref:32} {cand.risk_level or '-':6} item {cand.item_id}"
                  + (f"  ({detail})" if status != "deleted" and detail else ""))
    return 1 if s.unknown else 0


def cmd_reparse_entities(app: App, channel: str | None, limit: int | None) -> int:
    counts = app.store.reparse_entities(channel=normalize_username(channel) if channel else None, limit=limit)
    print(f"items re-parsed: {counts.pop('items', 0)}")
    for kind, n in sorted(counts.items(), key=lambda x: (-x[1], x[0])):
        print(f"  {kind:22} {n}")
    return 0


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, got {n}")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m parser", description="Door 1: Telegram channel collector")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("run-once", help="collect all active channels once")
    scan = sub.add_parser("scan-queued", help="run a pending manual scan when the collector is available")
    scan.add_argument("request_id")
    scan.add_argument("--channels-file", type=Path)
    d = sub.add_parser("daemon", help="collect every N minutes until stopped")
    d.add_argument("--interval", type=float, help="minutes between cycles (default from settings.yaml)")
    b = sub.add_parser("backfill", help="deep collection of one channel")
    b.add_argument("username")
    b.add_argument("--max-posts", type=int)
    b.add_argument("--days", type=int)
    a = sub.add_parser("add-channel", help="add a channel to the watch list")
    a.add_argument("username")
    a.add_argument("--tier", required=True, choices=TIERS,
                   help="high: every cycle with videos; control: every tiers.control_interval_hours, no videos; "
                        "off: not collected")
    a.add_argument("--category")
    a.add_argument("--added-by")
    a.add_argument("--no-probe", action="store_true", help="don't check the channel online first")
    m = sub.add_parser("fetch-media", help="download queued videos now, without a time budget")
    m.add_argument("--deferred", action="store_true",
                   help="also retry deferred videos, up to media.max_mb instead of videos.max_mb")
    m.add_argument("--limit", type=int)
    t = sub.add_parser("set-tier", help="set a listed channel's tier (channels.yaml + door1.db, logged to actions.log)")
    t.add_argument("username")
    t.add_argument("tier", choices=TIERS)
    pm = sub.add_parser("purge-media", help="report the space stored media of a tier takes (never deletes)")
    pm.add_argument("--tier", required=True, choices=TIERS)
    pm.add_argument("--videos-only", action="store_true")
    pm.add_argument("--dry-run", action="store_true", help="required: deletion is not enabled")
    sub.add_parser("status", help="show sources and counts")
    r = sub.add_parser("reparse-entities",
                       help="re-extract entities of stored posts from their snapshots (no network)")
    r.add_argument("--channel", help="only this channel's posts")
    r.add_argument("--limit", type=int)
    c = sub.add_parser("check-deleted",
                       help="are the posts the core rated risky still on their channel (t.me/<ch>/<id>?embed=1)")
    c.add_argument("--risk", action="append", choices=["high", "medium"],
                   help="risk level from the core's current analyses (repeatable; default: high and medium)")
    c.add_argument("--limit", type=_positive_int, help="posts to look up in this run (at most deleted.max_per_run)")
    c.add_argument("--force", action="store_true", help="also posts checked within deleted.recheck_hours")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    channels_file = getattr(args, "channels_file", None)
    settings = load_settings(channels_path=channels_file) if channels_file else load_settings()
    settings.ensure_dirs()
    setup_logging(settings)
    try:
        username = normalize_username(args.username) if hasattr(args, "username") else None
    except ChannelConfigError as e:
        print(e, file=sys.stderr)
        return 2
    app = App(settings)

    if args.command == "scan-queued":
        return cmd_scan_queued(app, args.request_id)
    if args.command == "status":
        return cmd_status(app)
    if args.command == "reparse-entities":
        return cmd_reparse_entities(app, args.channel, args.limit)
    if args.command == "add-channel":
        return asyncio.run(cmd_add_channel(app, username, args.category, args.added_by, not args.no_probe,
                                           args.tier))
    if args.command == "set-tier":
        # A short write of its own, like check-deleted: no collector lock needed.
        return cmd_set_tier(app, username, args.tier)
    if args.command == "purge-media":
        return cmd_purge_media(app, args.tier, args.videos_only, args.dry_run)
    if args.command == "check-deleted":
        # Not a collector: short writes of its own, so it runs next to the daemon without the lock.
        return asyncio.run(cmd_check_deleted(app, args.risk or ["high", "medium"], args.limit, args.force))

    try:
        with single_instance(settings):
            ScanQueue(app.store.Session).interrupt_running()
            aborted = app.store.abort_stale_runs()
            if aborted:
                log.warning("marked %d unfinished fetch run(s) from an earlier process as aborted", aborted)
            if args.command == "run-once":
                return asyncio.run(cmd_run_once(app))
            if args.command == "daemon":
                return asyncio.run(cmd_daemon(app, args.interval or settings.daemon.interval_minutes))
            if args.command == "backfill":
                return asyncio.run(cmd_backfill(app, username, args.max_posts, args.days))
            if args.command == "fetch-media":
                return asyncio.run(cmd_fetch_media(app, args.deferred, args.limit))
    except AlreadyRunning as e:
        log.error("%s", e)
        return 3
    return 2


if __name__ == "__main__":
    sys.exit(main())
