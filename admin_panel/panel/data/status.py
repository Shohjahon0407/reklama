"""Home page summary: process lights, counters and the latest events.

Built at most once per CACHE_SECONDS for all browser tabs together, so an open home page (polling
every 15 s) never adds more than one round of short queries.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime

from panel import timefmt
from panel.data import core as core_data
from panel.data import door1
from panel.data import system, monitoring
from panel.data.db import OUT_OF_SCOPE, Reader
from panel.labels import label
from panel.schemas import Counters, CycleInfo, DiskStatus, Event, ProcessStatus, StatusOut
from panel.settings import Settings

CACHE_SECONDS = 5.0
DISK_RED_BYTES = 10 * 1024 ** 3
DISK_YELLOW_BYTES = 20 * 1024 ** 3
YELLOW_FACTOR = 1.2  # parser: no activity for longer than this many intervals -> yellow
RED_FACTOR = 2.0


def parser_light(lock: system.LockInfo, cycle: CycleInfo | None, interval_min: float,
                 now: datetime) -> tuple[str, str]:
    last = cycle.last_activity_at if cycle else None
    age = (now - last).total_seconds() / 60 if last else None
    if lock.checked and lock.pid is None:
        tail = f"; oxirgi faollik {timefmt.ago(last, now)}" if last else ""
        return "red", "Parser jarayoni ishlamayapti (lock bo'sh)" + tail
    if age is None:
        return "yellow", "Hali bironta aylanish yozilmagan"
    if age > RED_FACTOR * interval_min:
        prefix = "Jarayon bor, lekin " if lock.pid else ""
        return "red", f"{prefix}{timefmt.ago(last, now)} dan beri yangi aylanish yo'q — parser to'xtagan bo'lishi mumkin"
    if age > YELLOW_FACTOR * interval_min:
        return "yellow", f"Oxirgi faollik {timefmt.ago(last, now)} (interval {interval_min:g} daq)"
    if not lock.checked:
        return "green", "Oxirgi aylanish yaqinda (jarayon holatini tekshirib bo'lmadi)"
    return "green", "Hozir aylanish ketmoqda" if cycle and cycle.running else "Ishlayapti"


def yadro_light(lock: system.LockInfo, queue: dict[str, int], stale_processing: int) -> tuple[str, str]:
    pending, processing = queue.get("pending", 0), queue.get("processing", 0)
    if lock.checked and lock.pid is None:
        if processing:
            return "red", (f"Yadro jarayoni yo'q, lekin {processing} ta post processing holatida qolgan "
                           "(yadro qayta ishga tushganda tiklanadi)")
        if pending:
            return "red", f"Yadro ishlamayapti; navbatda {pending} ta post"
        return "grey", "Yadro ishlamayapti; navbat bo'sh"
    if stale_processing:
        return "yellow", f"{stale_processing} ta post 30 daqiqadan beri processing holatida"
    if not lock.checked:
        return "yellow", "Jarayon holatini tekshirib bo'lmadi"
    return "green", f"Ishlayapti; navbatda {pending} ta" if pending else "Ishlayapti; navbat bo'sh"


def disk_light(free_bytes: int) -> str:
    if free_bytes < DISK_RED_BYTES:
        return "red"
    return "yellow" if free_bytes < DISK_YELLOW_BYTES else "green"


_cache: dict[Settings, tuple[float, StatusOut]] = {}
_lock = threading.Lock()


def get_status(settings: Settings, max_age: float = CACHE_SECONDS) -> StatusOut:
    with _lock:
        hit = _cache.get(settings)
        if hit and time.monotonic() - hit[0] < max_age:
            return hit[1]
        status = build_status(settings)
        _cache[settings] = (time.monotonic(), status)
        return status


DEMO_MESSAGE = "DEMO nusxa: jarayonlar kuzatilmaydi, ma'lumot nusxa olingan paytdagi holatda"


def build_status(settings: Settings, now: datetime | None = None) -> StatusOut:
    # A demo snapshot is frozen: "today" and "N minutes ago" are counted from the moment it was taken.
    demo_at = settings.demo_created_at if settings.read_only else None
    now = now or demo_at or timefmt.utcnow()
    today = timefmt.today_start_utc(now)
    parser_lock = system.lock_holder(settings.door1_data_dir / ".parser.lock")
    yadro_lock = system.lock_holder(settings.core_db.parent / ".yadro.lock")
    interval = None
    if parser_lock.pid:
        interval = system.interval_from_cmdline(system.process_cmdline(parser_lock.pid))
    interval = interval or system.parser_default_interval()

    with Reader.for_settings(settings) as r:
        recent = door1.cycles(r, limit=1)
        last_cycle = recent[0] if recent else None
        queue = door1.queue_counts(r)
        posts = door1.post_counts(r, today)
        counters = Counters(
            new_posts_today=posts["new_today"], new_posts_total=posts["total"], edits_today=posts["edits_today"],
            edits_total=posts["edits_total"], queue=queue, videos=door1.video_counts(r),
            deleted_total=door1.deleted_count(r),
        )
        activity = {}
        scan, scan_queued = (None, False) if settings.read_only else monitoring.scan_status(
            r, parser_lock.checked, parser_lock.pid,
        )
        scan_available = r.door_has("scan_cycles", "id")
        ads_channels = confirmed_channels = None
        if r.core.available:
            c = core_data.counters(r, today)
            counters.analysed_total = c["analysed"]
            counters.ads_today, counters.ads_total = c["ads_today"], c["ads_total"]
            counters.flagged_today, counters.flagged_total = c["flagged_today"], c["flagged_total"]
            counters.flagged_verified_total = c["flagged_verified_total"]
            counters.out_of_scope_total = c["out_of_scope"]
            counters.needs_review_total, counters.confirmed_total = c["needs_review"], c["confirmed"]
            counters.risk, counters.violation_categories = c["risk"], c["categories"]
            counters.cost_today_usd, counters.cost_total_usd = c["cost_today"], c["cost_total"]
            counters.tokens_today, counters.tokens_total = c["cost_tokens_today"], c["cost_tokens_total"]
            activity = core_data.yadro_activity(r, now)
            distinct = monitoring.channel_counts(r, today)
            ads_channels = len(distinct)
            if r.core.has_column("violations", "confirmed"):
                confirmed_channels = sum(bool(record["confirmed"]) for record in distinct.values())
        events = _events(r, now)
        core_info = r.core.info()

    light, message = parser_light(parser_lock, last_cycle, interval, now)
    if settings.read_only:
        light, message = "grey", DEMO_MESSAGE
    parser = ProcessStatus(
        name="parser", light=light, message=message, pid=parser_lock.pid, lock_checked=parser_lock.checked,
        last_activity_at=last_cycle.last_activity_at if last_cycle else None,
        details={"interval_minutes": interval},
    )
    light, message = yadro_light(yadro_lock, queue, activity.get("stale_processing", 0))
    if settings.read_only:
        light, message = "grey", DEMO_MESSAGE
    if not core_info.available and core_info.message:
        message += f" · {core_info.message}"
    yadro = ProcessStatus(
        name="yadro", light=light, message=message, pid=yadro_lock.pid, lock_checked=yadro_lock.checked,
        last_activity_at=activity.get("last_finished_at"),
        details={k: v for k, v in activity.items() if k != "last_finished_at"},
    )
    du = system.disk_usage(settings.door1_data_dir)
    disk = DiskStatus(path=str(du.path), free_bytes=du.free_bytes, total_bytes=du.total_bytes,
                      light=disk_light(du.free_bytes)) if du else None
    return StatusOut(generated_at=now, sandbox=settings.sandbox, demo_created_at=demo_at, core=core_info, parser=parser, yadro=yadro,
                     disk=disk, last_cycle=last_cycle, counters=counters, events=events,
                     scan=scan, manual_scan_queued=scan_queued, scan_available=scan_available,
                     ads_channels_today=ads_channels, confirmed_channels_today=confirmed_channels,
                     analysing_now=(activity.get("running", 0)
                                    if not settings.read_only and yadro_lock.pid else 0))


def _events(r: Reader, now: datetime, limit: int = 10) -> list[Event]:
    events: list[Event] = []
    for s in door1.recent_snapshots(r, limit):
        at = timefmt.parse_db_time(s["captured_at"])
        if at is None:
            continue
        first = s["version"] == 1
        events.append(Event(at=at, kind="new_post" if first else "edit",
                            title=("Yangi post " if first else f"Tahrir (v{s['version']}) ") + s["external_ref"],
                            link=f"/items/{s['item_id']}"))
    for x in door1.recent_run_errors(r, limit):
        at = timefmt.parse_db_time(x["at"])
        if at is None:
            continue
        who = f"@{x['username']}" if x["username"] else x["mode"]
        events.append(Event(at=at, kind="parser_error", title=f"Parser xatosi: {who} ({x['status']})",
                            detail=door1.errors_text(x["errors"])[:300], link="/runs"))
    if r.core.available:
        for a in core_data.recent_analyses(r, limit):
            at = timefmt.parse_db_time(a["finished_at"])
            if at is None:
                continue
            ref = a["external_ref"] or a["item_id"][:8]
            if a["status"] == "error":
                events.append(Event(at=at, kind="analysis_error", title=f"Tahlil xatosi: {ref}",
                                    detail=(a["error"] or "")[:300], link=f"/items/{a['item_id']}"))
            else:
                if a["is_ad"] is None:
                    ad = "reklama turi aniqlanmagan"
                else:
                    ad = "reklama" if a["is_ad"] else "reklama emas"
                extra = f", {a['nv']} ta signal" if a["nv"] else ""
                if a["scope"] == OUT_OF_SCOPE:
                    extra += ", doiradan tashqari"
                events.append(Event(at=at, kind="analysis_done",
                                    title=f"Tahlil tugadi: {ref} ({ad}, xavf: {label(a['risk_level'], 'risk')}{extra})",
                                    link=f"/items/{a['item_id']}"))
    events.sort(key=lambda e: e.at, reverse=True)
    return events[:limit]
