"""check-deleted: are the posts the core rated risky still on their channel?

Each post is looked up at https://t.me/<channel>/<post_id>?embed=1 (decision rule, from live pages
saved on 2026-12-02 in tests/fixtures/embed_*.html):
- the page holds a .tgme_widget_message with data-post            -> exists
- .tgme_widget_message_error says "Post not found"                -> deleted
- .tgme_widget_message_error says "Channel with username @x not found" -> channel_missing (renamed or
  removed: nothing is said about the post itself, so nothing is marked; the channel's other posts in
  the same run are not looked up again)
- anything else, an HTTP error or no answer                       -> unknown, nothing is changed

Posts of channels whose tier is off (or unset) are not looked up: off channels get no requests at all.

A deleted post gets items.deleted_at (kept once set) and deleted_checked_at; its snapshots, media and
entities stay as evidence. Writes are single short UPDATEs, so this runs safely next to the daemon.
At most deleted.max_per_run look-ups per run, deleted.interval_sec apart; after
deleted.max_consecutive_errors HTTP/network failures in a row the run stops (Telegram is not answering).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx
from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import select, update
from sqlalchemy.orm import sessionmaker

from db.models import Item, Source, utcnow
from parser import selectors as S
from parser.channels import COLLECTED_TIERS
from parser.fetcher import BASE, Fetcher, FetchError
from parser.settings import Settings

log = logging.getLogger(__name__)

# Error box of the single-post embed page (the post itself is S.MESSAGE).
EMBED_ERROR = ".tgme_widget_message_error"
POST_NOT_FOUND = "post not found"
CHANNEL_NOT_FOUND = re.compile(r"channel with username\s*@?\S+\s*not found")
RISK_ORDER = {"high": 0, "medium": 1, "low": 2}
_USERNAME = re.compile(r"[A-Za-z0-9_]{3,64}")
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


@dataclass
class Candidate:
    item_id: str
    channel: str
    post_id: int
    risk_level: str | None
    deleted_at: datetime | None
    checked_at: datetime | None

    @property
    def ref(self) -> str:
        return f"{self.channel}/{self.post_id}"

    @property
    def url(self) -> str:
        return f"{BASE}/{self.channel}/{self.post_id}?embed=1"


@dataclass
class Summary:
    checked: int = 0
    requests: int = 0  # look-ups sent to t.me (a channel found missing is not asked about twice)
    deleted: int = 0
    newly_deleted: int = 0
    exists: int = 0
    back: int = 0  # had deleted_at, but the post is there again
    channel_missing: int = 0
    unknown: int = 0
    skipped: int = 0  # checked within recheck_hours
    not_in_door: int = 0  # rated by the core, but no such item (or no channel/post id) here
    off_tier: int = 0  # the channel is off (or has no tier): no request goes to it
    left_for_next_run: int = 0  # over the per-run limit, or after the run stopped early
    stopped: str | None = None  # why the run ended before its limit
    results: list[tuple[Candidate, str, str | None]] = field(default_factory=list)


def classify_embed(page: str) -> tuple[str, str | None]:
    """(exists | deleted | channel_missing | unknown, detail) for a t.me/<channel>/<id>?embed=1 page."""
    tree = LexborHTMLParser(page or "")
    msg = tree.css_first(S.MESSAGE)
    if msg is not None:
        return "exists", msg.attributes.get("data-post")
    err = tree.css_first(EMBED_ERROR)
    if err is None:
        return "unknown", "neither a post nor an error message on the page"
    text = " ".join(err.text(separator=" ").split())
    low = text.lower()
    if low == POST_NOT_FOUND:
        return "deleted", text
    if CHANNEL_NOT_FOUND.fullmatch(low):
        return "channel_missing", text
    return "unknown", text


def select_candidates(session_factory: sessionmaker, risky: list[dict], now: datetime, recheck_hours: float,
                      force: bool = False) -> tuple[list[Candidate], int, int, int]:
    """(posts to check, never checked or longest ago first; skipped as checked recently; not in the door;
    skipped because the channel's tier is off)."""
    order = {r["item_id"]: n for n, r in enumerate(risky)}
    risk = {r["item_id"]: r.get("risk_level") for r in risky}
    ids = list(order)
    rows = []
    with session_factory() as s:
        for n in range(0, len(ids), 500):
            rows += s.execute(
                select(Item.id, Item.post_id, Item.external_ref, Item.deleted_at, Item.deleted_checked_at,
                       Source.username, Source.tier)
                .outerjoin(Source, Source.id == Item.source_id)
                .where(Item.id.in_(ids[n:n + 500]))).all()
    fresh_after = now - timedelta(hours=recheck_hours)
    due, skipped, off = [], 0, 0
    for item_id, post_id, ref, deleted_at, checked_at, username, tier in rows:
        head, _, tail = (ref or "").partition("/")
        channel = username or head
        post_id = post_id if post_id is not None else (int(tail) if tail.isdigit() else None)
        if post_id is None or not _USERNAME.fullmatch(channel or ""):
            log.warning("item %s (%s): no channel username/post id to look up", item_id, ref)
            continue
        if tier not in COLLECTED_TIERS:
            off += 1
            continue
        if checked_at is not None and checked_at > fresh_after and not force:
            skipped += 1
            continue
        due.append(Candidate(item_id, channel, post_id, risk[item_id], deleted_at, checked_at))
    due.sort(key=lambda c: (c.checked_at is not None, c.checked_at or _EPOCH, RISK_ORDER.get(c.risk_level, 9),
                            order[c.item_id]))
    return due, skipped, len(ids) - len(due) - skipped - off, off


async def probe(fetcher: Fetcher, cand: Candidate) -> tuple[str, str | None, bool]:
    """(status, detail, failed): failed means no usable answer (HTTP error, network, retries used up)."""
    try:
        resp = await fetcher.get(cand.url)
    except (FetchError, httpx.HTTPError) as e:
        return "unknown", str(e), True
    if resp.status_code != 200:
        return "unknown", f"HTTP {resp.status_code}", True
    return (*classify_embed(resp.text), False)


def record(session_factory: sessionmaker, cand: Candidate, status: str, now: datetime) -> bool:
    """Writes the outcome; True when deleted_at was set by this call."""
    if status not in ("deleted", "exists"):
        return False
    with session_factory.begin() as s:
        newly = False
        if status == "deleted":
            res = s.execute(update(Item).where(Item.id == cand.item_id, Item.deleted_at.is_(None))
                            .values(deleted_at=now))
            newly = res.rowcount == 1
        s.execute(update(Item).where(Item.id == cand.item_id).values(deleted_checked_at=now))
    return newly


async def check_deleted(settings: Settings, session_factory: sessionmaker, fetcher: Fetcher, risky: list[dict], *,
                        force: bool = False, limit: int | None = None, sleep=asyncio.sleep,
                        clock=utcnow) -> Summary:
    """Looks up at most deleted.max_per_run posts, deleted.interval_sec apart."""
    cfg = settings.deleted
    limit = cfg.max_per_run if limit is None else max(0, min(limit, cfg.max_per_run))
    due, skipped, missing, off = select_candidates(session_factory, risky, clock(), cfg.recheck_hours, force)
    out = Summary(skipped=skipped, not_in_door=missing, off_tier=off)
    gone: dict[str, str | None] = {}  # channels found missing in this run -> Telegram's message
    failures = 0  # HTTP/network failures in a row
    for n, cand in enumerate(due):
        key = cand.channel.lower()
        if key in gone:
            status, detail = "channel_missing", gone[key]
        else:
            if out.requests >= limit:
                out.left_for_next_run = len(due) - n
                break
            if cfg.max_consecutive_errors and failures >= cfg.max_consecutive_errors:
                out.stopped = f"{failures} HTTP/network failures in a row"
                out.left_for_next_run = len(due) - n
                log.warning("stopping: %s; %d post(s) left for the next run", out.stopped, len(due) - n)
                break
            if out.requests:
                await sleep(cfg.interval_sec)
            out.requests += 1
            status, detail, failed = await probe(fetcher, cand)
            failures = failures + 1 if failed else 0
            if status == "channel_missing":
                gone[key] = detail
        out.checked += 1
        newly = record(session_factory, cand, status, clock())
        if status == "deleted":
            out.deleted += 1
            out.newly_deleted += newly
            log.info("%s (%s): deleted by the channel%s", cand.ref, cand.item_id, "" if newly else " (already marked)")
        elif status == "exists":
            out.exists += 1
            if cand.deleted_at is not None:
                out.back += 1
                log.warning("%s (%s): marked deleted at %s, but the post is there again; deleted_at kept",
                            cand.ref, cand.item_id, cand.deleted_at)
            if detail and detail.lower() != cand.ref.lower():
                log.info("%s: the embed shows post %s", cand.ref, detail)
        elif status == "channel_missing":
            out.channel_missing += 1
            log.warning("%s: %s (renamed or removed channel); nothing marked", cand.ref, detail)
        else:
            out.unknown += 1
            log.warning("%s: could not tell (%s); nothing changed", cand.ref, detail)
        out.results.append((cand, status, detail))
    return out
