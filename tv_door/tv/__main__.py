"""python -m tv <command>. See README.md."""

from __future__ import annotations

import argparse
import fcntl
import logging
import logging.handlers
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select

from tv import capture as cap_mod
from tv import epg, hour_load, live, windows
from tv.itv import ItvClient, ItvError, Unauthorized, feed_summary, redact
from tv.media import MediaError, chromaprint, require_ffmpeg
from tv.process import Processor
from tv.settings import Settings, load_channels, load_manual_windows, load_settings
from tv.store import active_sources, open_db, sync_sources
from tvdb.models import AdWindow, Airing, Block, Capture, Creative, HourLoad, Item, Programme

log = logging.getLogger("tv")


def setup_logging(settings: Settings, verbose: bool = False) -> None:
    fmt = logging.Formatter("%(asctime)sZ %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%S")
    fmt.converter = time.gmtime
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(settings.logs_dir / "tv.log", maxBytes=10 * 1024 * 1024, backupCount=5,
                                              encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    for noisy in ("httpx", "httpcore", "alembic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@contextmanager
def single_instance(settings: Settings):
    path = settings.data_dir / ".tv.lock"
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"another tv process holds {path}") from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _day(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


# ------------------------------------------------------------------ commands

def cmd_check(args, settings, db) -> int:
    """Session, feed and archive manifest of one channel; with --record-test also proves that the archive
    URL really seeks (two 40 s recordings 15 s apart must align at a 15 s shift)."""
    require_ffmpeg()
    sources = {s.username: s for s in sync_sources(db.Session, load_channels()).values()}
    src = sources.get(args.channel)
    if src is None:
        print(f"unknown channel {args.channel!r}; known: {', '.join(sorted(sources))}")
        return 2
    with ItvClient(settings) as client:
        try:
            print("tariff:", client.me())
            feed = client.show(src.external_id)
        except Unauthorized as e:
            print(f"UNAUTHORIZED: {e}\n-> log in at itv.uz again and paste the new tokens into main_yadro/.env")
            return 3
        print("feed:", feed_summary(feed))
        at = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
        try:
            url = client.archive_url(feed, at)
        except ItvError as e:
            print("archive:", e)
            return 4
        final, text = cap_mod.fetch_manifest(url, settings)
        from tv import manifest as mf

        info = mf.inspect(text)
        print("archive manifest:", redact(final))
        print("  ", info.summary())
        if info.protected:
            print(f"DRM/PROTECTION FOUND ({', '.join(info.protection)}): recording is not allowed; stop here.")
            return 5
        print("   no content protection markers")
        if not args.record_test:
            return 0
        # 100 s is longer than the 48 s playlist window: a reader that loops over the window shows up here.
        clips, pdts = [], []
        for shift in (0, 15):
            u = client.archive_url(feed, at + shift)
            fu, ft = cap_mod.fetch_manifest(u, settings)
            _, in_url, _, _ = cap_mod.input_plan(fu, ft, settings)
            pdts.append(cap_mod.first_programme_time(in_url, settings))
            out = settings.capture_dir / f"_check_{shift}.mp4"
            out.parent.mkdir(parents=True, exist_ok=True)
            res = cap_mod.fetch_clip(in_url, pdts[-1] or datetime.fromtimestamp(at + shift, timezone.utc), 100, out,
                                     settings)
            print(f"   clip {shift}: {res.segments} segments, {res.missing_sec:.0f} s missing")
            clips.append(out)
        from tv import fingerprint as fpm

        a, b = chromaprint(clips[0]), chromaprint(clips[1])
        loop = max(fpm.loop_share(a), fpm.loop_share(b))
        if loop[0] > 0.5:
            for c in clips:
                c.unlink(missing_ok=True)
            print(f"record-test: a recording repeats itself every {loop[1]:.1f} s -> the playlist is read in a loop")
            return 6
        found = fpm.mine({0: a, 1: b}, min_items=fpm.sec_to_items(10))
        for c in clips:
            c.unlink(missing_ok=True)
        cross = [m for m in found if m.a == 0 and m.b == 1]
        if not cross:
            print("record-test: the two recordings share no audio -> START_AT does not seek as expected")
            return 6
        best = max(cross, key=lambda m: m.a1 - m.a0)  # a spot can repeat inside the clips too
        shift = fpm.items_to_sec(best.a0 - best.b0)
        if None in pdts:
            print(f"record-test: audio shift {shift:.1f}s for 15 s requested; no PROGRAM-DATE-TIME to compare")
            return 6
        labelled = (pdts[1] - pdts[0]).total_seconds()
        print(f"record-test: audio shift {shift:.1f}s, playlist clock shift {labelled:.1f}s (15 s requested; the "
              f"archive snaps to its 4 s segment grid)")
        return 0 if abs(shift - labelled) < 1.0 else 6


def cmd_channels(args, settings, db) -> int:
    with ItvClient(settings) as client:
        for c in client.channels(args.category):
            print(f"{c['channelId']:>4}  {c['channelTitle']}")
    return 0


def cmd_epg_sync(args, settings, db) -> int:
    sync_sources(db.Session, load_channels())
    with ItvClient(settings) as client:
        for src in active_sources(db.Session, args.channel):
            epg.sync(db.Session, client, src, settings)
    return 0


def cmd_windows(args, settings, db) -> int:
    sync_sources(db.Session, load_channels())
    stats = windows.plan(db.Session, settings, active_sources(db.Session, args.channel), load_manual_windows(),
                         from_epg=args.from_epg, day=_day(args.date))
    print(stats)
    return 0


def _capture_pending(settings, db, channel: str | None, day: date | None, limit: int | None,
                     kind: str | None = None) -> dict:
    """Records pending windows, settings.capture.parallel at a time (each one takes its own length in real
    time). Content protection, a full disk or a lost session stops every window not yet started."""
    stats = {"ok": 0, "failed": 0, "drm_blocked": 0}
    sources = {s.id: s for s in active_sources(db.Session, channel)}
    feeds: dict[int, dict] = {}
    todo = [w for w in windows.pending(db.Session, settings, day=day, kind=kind) if w.source_id in sources]
    todo = todo[:limit] if limit else todo
    stop = threading.Event()
    lock = threading.Lock()

    def one(w) -> None:
        if stop.is_set():
            return
        try:
            cap_mod.record_window(db.Session, settings, client, w, sources[w.source_id], feeds)
            key = "ok"
        except cap_mod.DrmBlocked as e:
            stop.set()
            key = "drm_blocked"
            log.error("content protection on %s (%s): recording stopped for this run",
                      sources[w.source_id].username, e)
        except cap_mod.DiskFull as e:
            stop.set()
            key = None
            log.error("disk: %s; recording stopped", e)
        except Unauthorized as e:
            stop.set()
            key = None
            log.error("itv session: %s; log in again and update main_yadro/.env", e)
        except (MediaError, ItvError) as e:
            key = "failed"
            log.warning("window %s: %s", w.id, redact(str(e)))
            feeds.pop(w.source_id, None)  # stream tokens expire: fetch a fresh feed next time
        if key:
            with lock:
                stats[key] += 1

    with ItvClient(settings) as client:
        try:
            for sid in {w.source_id for w in todo}:  # one show call per channel, not one per thread
                feeds[sid] = (time.monotonic(), client.show(sources[sid].external_id))
        except (Unauthorized, ItvError) as e:
            log.error("itv: %s; nothing recorded", redact(str(e)))
            return stats
        with ThreadPoolExecutor(max_workers=max(1, settings.capture.parallel)) as pool:
            list(pool.map(one, todo))
    return stats


def cmd_capture(args, settings, db) -> int:
    require_ffmpeg()
    sync_sources(db.Session, load_channels())
    with single_instance(settings):
        if args.live:
            src = active_sources(db.Session, args.channel)
            if len(src) != 1:
                print("--live needs one enabled --channel")
                return 2
            with ItvClient(settings) as client:
                cap = cap_mod.record_live(db.Session, settings, client, src[0], args.minutes)
            print(f"live capture {cap.id}: {cap.status} {cap.duration_sec}s")
            return 0
        print(_capture_pending(settings, db, args.channel, _day(args.date), args.limit, args.kind))
    return 0


def cmd_process(args, settings, db) -> int:
    require_ffmpeg()
    with single_instance(settings):
        print(Processor(db.Session, settings).run())
        rows = hour_load.compute(db.Session, settings)
    for r in rows:
        print(f"hour {r.hour_start.astimezone(settings.tz):%Y-%m-%d %H:%M}: {r.ad_seconds:.0f}s ads = {r.pct:.1f}%")
    return 0


def cmd_hour_load(args, settings, db) -> int:
    for r in hour_load.compute(db.Session, settings):
        print(f"source {r.source_id} {r.hour_start.astimezone(settings.tz):%Y-%m-%d %H:%M}: "
              f"{r.ad_seconds:.0f}s ads in {r.covered_seconds:.0f}s recorded = {r.pct:.1f}% ({r.blocks} block(s))")
    return 0


def run_cycle(settings, db, channel: str | None = None, day: date | None = None, epg_refresh: bool = True) -> dict:
    sync_sources(db.Session, load_channels())
    sources = active_sources(db.Session, channel)
    if epg_refresh:
        with ItvClient(settings) as client:
            for src in sources:
                try:
                    epg.sync(db.Session, client, src, settings)
                except ItvError as e:
                    log.warning("%s EPG: %s", src.username, e)
    windows.plan(db.Session, settings, sources, load_manual_windows(), day=day)
    cap = _capture_pending(settings, db, channel, day, None)
    proc = Processor(db.Session, settings).run()
    loads = hour_load.compute(db.Session, settings)
    return {"capture": cap, "process": proc, "hour_load": len(loads)}


def cmd_run(args, settings, db) -> int:
    require_ffmpeg()
    with single_instance(settings):
        print(run_cycle(settings, db, args.channel, _day(args.date)))
    return 0


def cmd_daemon(args, settings, db) -> int:
    require_ffmpeg()
    with single_instance(settings):
        last_epg = 0.0
        while True:
            refresh = time.time() - last_epg > 6 * 3600
            try:
                log.info("cycle: %s", run_cycle(settings, db, epg_refresh=refresh))
                if refresh:
                    last_epg = time.time()
            except Exception:  # noqa: BLE001 - the daemon keeps running; the error is logged
                log.exception("cycle failed")
            time.sleep(args.interval * 60)


def cmd_live(args, settings, db) -> int:
    require_ffmpeg()
    sync_sources(db.Session, load_channels())
    src = active_sources(db.Session)
    if args.channel:
        src = [s for s in src if s.username in args.channel]
    if not src or (args.channel and len(src) != len(set(args.channel))):
        print("live: unknown or disabled --channel; enabled: " + ", ".join(s.username for s in active_sources(db.Session)))
        return 2
    with single_instance(settings):
        live.LiveMonitor(db.Session, settings, src, chunk_min=args.chunk_min, lag_sec=args.lag_sec,
                         max_behind_min=args.max_behind_min).run()
    return 0


def cmd_status(args, settings, db) -> int:
    with db.Session() as s:
        def count(model, *where):
            q = select(func.count()).select_from(model)
            for w in where:
                q = q.where(w)
            return s.scalar(q)

        print("programmes:", count(Programme))
        print("windows:", dict(s.execute(select(AdWindow.kind, func.count()).group_by(AdWindow.kind)).all()),
              dict(s.execute(select(AdWindow.status, func.count()).group_by(AdWindow.status)).all()))
        print("captures:", dict(s.execute(select(Capture.status, func.count()).group_by(Capture.status)).all()),
              "raw kept:", count(Capture, Capture.path.is_not(None)))
        print("blocks:", count(Block), " creatives:", count(Creative), " repeated:",
              count(Creative, Creative.seen_once.is_(False)), " airings:", count(Airing))
        print("items:", dict(s.execute(select(Item.analysis_status, func.count()).group_by(Item.analysis_status)).all()))
        for r in s.scalars(select(HourLoad).order_by(HourLoad.hour_start)):
            print(f"hour_load source {r.source_id} {r.hour_start.astimezone(settings.tz):%Y-%m-%d %H:%M}: "
                  f"{r.pct:.1f}% ({r.ad_seconds:.0f}s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m tv", description="Door 2: TV ad breaks from itv.uz")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="session, feed, archive manifest and DRM check of one channel")
    c.add_argument("--channel", default="zortv")
    c.add_argument("--record-test", action="store_true", help="also prove START_AT seeks (2 x 40 s recording)")
    c.set_defaults(fn=cmd_check)

    c = sub.add_parser("channels", help="iTV channel list (read-only)")
    c.add_argument("--category", type=int, default=8)
    c.set_defaults(fn=cmd_channels)

    c = sub.add_parser("epg-sync")
    c.add_argument("--channel")
    c.set_defaults(fn=cmd_epg_sync)

    c = sub.add_parser("windows", help="plan ad windows (EPG boundaries + config/ad_windows.yaml)")
    c.add_argument("--channel")
    c.add_argument("--date", help="local date YYYY-MM-DD (EPG windows of that day only)")
    c.add_argument("--from-epg", action=argparse.BooleanOptionalAction, default=True)
    c.set_defaults(fn=cmd_windows)

    c = sub.add_parser("capture", help="record pending windows from the archive (or --live)")
    c.add_argument("--channel")
    c.add_argument("--date")
    c.add_argument("--limit", type=int)
    c.add_argument("--kind", choices=["epg", "manual", "full_hour"])
    c.add_argument("--live", action="store_true")
    c.add_argument("--minutes", type=float, default=10)
    c.set_defaults(fn=cmd_capture)

    c = sub.add_parser("process", help="cuts, repeats, blocks, creatives, clips, items; deletes raw recordings")
    c.set_defaults(fn=cmd_process)

    c = sub.add_parser("hour-load", help="recompute per-hour ad share of full_hour recordings")
    c.set_defaults(fn=cmd_hour_load)

    c = sub.add_parser("run", help="one cycle: epg-sync, windows, capture, process, hour-load")
    c.add_argument("--channel")
    c.add_argument("--date")
    c.set_defaults(fn=cmd_run)

    c = sub.add_parser("daemon")
    c.add_argument("--interval", type=float, default=30, help="minutes between cycles")
    c.set_defaults(fn=cmd_daemon)

    c = sub.add_parser("live", help="near-real-time: contiguous archive chunks behind the live edge, processed at once")
    c.add_argument("--channel", action="append", help="repeatable; default: every enabled channel")
    c.add_argument("--chunk-min", type=float, default=10, help="minutes per recording")
    c.add_argument("--lag-sec", type=float, default=90, help="how far behind the live edge a chunk starts")
    c.add_argument("--max-behind-min", type=float, default=30,
                   help="further behind than this, jump to the live edge and leave the gap to an archive run")
    c.set_defaults(fn=cmd_live)

    c = sub.add_parser("status")
    c.set_defaults(fn=cmd_status)

    args = p.parse_args(argv)
    settings = load_settings()
    setup_logging(settings, args.verbose)
    db = open_db(settings)
    return args.fn(args, settings, db) or 0


if __name__ == "__main__":
    sys.exit(main())
