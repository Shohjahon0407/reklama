from __future__ import annotations

import gzip
import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, sessionmaker

from db.models import Entity, FetchRun, Item, Media, Snapshot, Source
from parser.channels import COLLECTED_TIERS, ChannelCfg
from parser.entities import FoundEntity, extract_entities
from parser.fetcher import ChannelPage
from parser.media import StoredMedia
from parser.parse import ParsedChannel, ParsedMedia, ParsedPost, parse_message
from parser.safety import is_blocked_mime, is_blocked_name
from parser.selectors import MESSAGE as MESSAGE_SELECTOR
from parser.textutil import language_hint, normalize_for_hash

GATE = "telegram"
PLATFORM = "telegram"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _sha256(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _extras(post: ParsedPost) -> dict:
    poll = None
    if post.poll:
        # Vote percentages change all the time and are not content.
        poll = {"question": post.poll.get("question"), "options": [o.get("text") for o in post.poll["options"]]}
    return {
        "buttons": [[b.get("text"), b.get("url")] for b in post.buttons],
        "poll": poll,
        "link_preview": (post.link_preview or {}).get("url"),
    }


def media_sig(m: ParsedMedia) -> str:
    return f"{m.kind}|{urlsplit(m.url).path if m.url else m.fingerprint_hint()}"


def quick_sig(post: ParsedPost) -> str:
    """Cheap change check that needs no downloads: text, buttons/poll/preview, media URL paths."""
    return _sha256(json.dumps(
        {"text": normalize_for_hash(post.text), "extras": _extras(post),
         "media": [media_sig(m) for m in post.media]},
        ensure_ascii=False, sort_keys=True,
    ))


def content_hash(post: ParsedPost, stored: list[StoredMedia]) -> str:
    """sha256 of the normalized text, buttons/poll/preview link and media file hashes."""
    return _sha256(json.dumps(
        {"text": normalize_for_hash(post.text), "extras": _extras(post),
         "media": [s.fingerprint for s in stored]},
        ensure_ascii=False, sort_keys=True,
    ))


@dataclass
class PageContext:
    page: ChannelPage
    username: str
    saved_path: str | None = None


@dataclass
class ItemState:
    id: str
    content_hash: str
    quick_sig: str | None
    text: str


@dataclass
class VideoJob:
    media_id: int
    url: str
    position: int
    status: str
    attempts: int
    channel: str
    post_id: int


@dataclass
class RunStats:
    pages_fetched: int = 0
    new_count: int = 0
    edited_count: int = 0
    unchanged_count: int = 0
    media_stored: int = 0
    errors: list = field(default_factory=list)


class Store:
    def __init__(self, session_factory: sessionmaker, data_dir: Path):
        self.Session = session_factory
        self.data_dir = data_dir

    # ---- sources ----

    def sync_sources(self, cfgs: list[ChannelCfg]) -> None:
        names = {c.username for c in cfgs}
        with self.Session.begin() as s:
            existing = {src.username: src for src in s.scalars(select(Source).where(Source.platform == PLATFORM))}
            for cfg in cfgs:
                src = existing.get(cfg.username)
                if src is None:
                    s.add(Source(platform=PLATFORM, username=cfg.username, category=cfg.category,
                                 is_active=cfg.active, tier=cfg.tier, added_by="config", added_at=utcnow()))
                else:
                    src.is_active = cfg.active
                    src.tier = cfg.tier
                    if cfg.category:
                        src.category = cfg.category
            for src in existing.values():
                if src.added_by == "config" and src.username not in names:
                    src.is_active = False

    def add_source(self, username: str, category: str | None, added_by: str | None,
                   tier: str | None = None) -> Source:
        with self.Session.begin() as s:
            src = s.scalar(select(Source).where(Source.platform == PLATFORM, Source.username == username))
            if src is None:
                src = Source(platform=PLATFORM, username=username, category=category,
                             is_active=True, tier=tier, added_by=added_by, added_at=utcnow())
                s.add(src)
            else:
                src.is_active = True
                if category:
                    src.category = category
                if tier:
                    src.tier = tier
            s.flush()
            s.expunge(src)
        return src

    def active_sources(self) -> list[Source]:
        with self.Session() as s:
            return list(s.scalars(
                select(Source).where(Source.platform == PLATFORM, Source.is_active.is_(True)).order_by(Source.id)
            ))

    def all_sources(self) -> list[Source]:
        with self.Session() as s:
            return list(s.scalars(select(Source).where(Source.platform == PLATFORM).order_by(Source.id)))

    def collected_sources(self) -> list[Source]:
        """Active sources whose tier is collected at all (high, control); due-ness is the runner's call."""
        with self.Session() as s:
            return list(s.scalars(
                select(Source).where(Source.platform == PLATFORM, Source.is_active.is_(True),
                                     Source.tier.in_(COLLECTED_TIERS)).order_by(Source.id)
            ))

    def get_source(self, username: str) -> Source | None:
        with self.Session() as s:
            return s.scalar(select(Source).where(Source.platform == PLATFORM, Source.username == username))

    def update_source(self, source_id: int, **fields) -> None:
        with self.Session.begin() as s:
            s.execute(update(Source).where(Source.id == source_id).values(**fields))

    def update_source_info(self, source_id: int, channel: ParsedChannel) -> None:
        fields = {"status": "ok", "last_error": None}
        if channel.title:
            fields["title"] = channel.title
        if channel.subscribers is not None:
            fields["subscribers"] = channel.subscribers
        self.update_source(source_id, **fields)

    # ---- fetch runs ----

    def abort_stale_runs(self) -> int:
        with self.Session.begin() as s:
            res = s.execute(update(FetchRun).where(FetchRun.status == "running")
                            .values(status="aborted", finished_at=utcnow()))
            return res.rowcount or 0

    def start_run(self, cycle_id: str, source: Source | None, mode: str) -> int:
        with self.Session.begin() as s:
            run = FetchRun(cycle_id=cycle_id, source_id=source.id if source else None,
                           username=source.username if source else None,
                           mode=mode, status="running", started_at=utcnow(), errors=[])
            s.add(run)
            s.flush()
            return run.id

    def finish_run(self, run_id: int, stats: RunStats, status: str) -> None:
        with self.Session.begin() as s:
            s.execute(update(FetchRun).where(FetchRun.id == run_id).values(
                status=status, finished_at=utcnow(), pages_fetched=stats.pages_fetched,
                new_count=stats.new_count, edited_count=stats.edited_count,
                unchanged_count=stats.unchanged_count, media_stored=stats.media_stored,
                errors=stats.errors[:200],
            ))

    # ---- video queue ----

    def video_jobs(self, statuses: tuple[str, ...], limit: int | None = None) -> list[VideoJob]:
        """Videos to download, oldest first. Only ones the web preview actually serves, and only of
        high-tier channels: a video queued before its channel went to control/off stays queued."""
        q = (select(Media.id, Media.original_url, Media.position, Media.status, Media.meta,
                    Item.external_ref, Item.post_id)
             .join(Item, Item.id == Media.item_id)
             .join(Source, Source.id == Item.source_id)
             .where(Media.type == "video", Media.status.in_(statuses), Source.tier == "high")
             .order_by(Media.id))
        if limit:
            q = q.limit(limit * 3)
        jobs = []
        with self.Session() as s:
            for r in s.execute(q):
                meta = r.meta or {}
                if not meta.get("downloadable"):
                    continue
                jobs.append(VideoJob(media_id=r.id, url=r.original_url, position=r.position,
                                     status=r.status, attempts=int(meta.get("attempts", 0)),
                                     channel=r.external_ref.split("/")[0], post_id=r.post_id))
        return jobs[:limit] if limit else jobs

    def update_media(self, media_id: int, meta_updates: dict | None = None, **fields) -> bool:
        """False when the row is gone (the post was edited and its media replaced meanwhile)."""
        with self.Session.begin() as s:
            m = s.get(Media, media_id)
            if m is None:
                return False
            for k, v in fields.items():
                setattr(m, k, v)
            if meta_updates:
                m.meta = {**(m.meta or {}), **meta_updates}
            return True

    # ---- items ----

    def load_item(self, external_ref: str) -> ItemState | None:
        with self.Session() as s:
            row = s.execute(
                select(Item.id, Item.content_hash, Item.raw_meta, Item.text)
                .where(Item.gate == GATE, Item.external_ref == external_ref)
            ).first()
        if row is None:
            return None
        return ItemState(id=row.id, content_hash=row.content_hash,
                         quick_sig=(row.raw_meta or {}).get("quick_sig"), text=row.text)

    def insert_new(self, source_id: int, post: ParsedPost, stored: list[StoredMedia],
                   entities: list[FoundEntity], chash: str, ctx: PageContext) -> bool:
        """False if another writer inserted the same post first."""
        now = ctx.page.captured_at or utcnow()
        page_path = self._save_page(ctx)
        try:
            with self.Session.begin() as s:
                item = Item(
                    gate=GATE, source_id=source_id, external_ref=post.external_ref, post_id=post.post_id,
                    url=post.url, text=post.text, text_html=post.text_html,
                    language_hint=language_hint(post.text), posted_at=post.posted_at,
                    fetched_at=now, last_seen_at=now, views=post.views,
                    author_signature=post.author_signature, forwarded_from=post.forwarded_from,
                    is_edited=False, content_hash=chash, analysis_status="pending",
                    raw_meta=_raw_meta(post),
                )
                item.media = _media_rows(stored)
                item.entities = _entity_rows(entities)
                item.snapshots = [_snapshot(post, stored, chash, ctx, page_path, version=1)]
                s.add(item)
        except IntegrityError:
            return False
        return True

    def record_edit(self, state: ItemState, post: ParsedPost, stored: list[StoredMedia],
                    entities: list[FoundEntity], chash: str, ctx: PageContext) -> None:
        """Adds a new snapshot version; earlier snapshots are never touched."""
        now = ctx.page.captured_at or utcnow()
        page_path = self._save_page(ctx)
        with self.Session.begin() as s:
            item = s.get(Item, state.id)
            version = (s.scalar(select(func.max(Snapshot.version)).where(Snapshot.item_id == item.id)) or 0) + 1
            item.text = post.text
            item.text_html = post.text_html
            item.language_hint = language_hint(post.text)
            item.views = post.views
            item.author_signature = post.author_signature
            item.forwarded_from = post.forwarded_from
            item.content_hash = chash
            item.is_edited = True
            item.fetched_at = now
            item.last_seen_at = now
            # New content has to be analysed again.
            item.analysis_status = "pending"
            item.raw_meta = _raw_meta(post)
            item.media = _media_rows(stored)
            item.entities = _entity_rows(entities)
            s.add(_snapshot(post, stored, chash, ctx, page_path, version=version, item_id=item.id))

    def touch(self, state: ItemState, post: ParsedPost, seen_at: datetime, new_quick_sig: str | None = None) -> None:
        with self.Session.begin() as s:
            item = s.get(Item, state.id)
            item.views = post.views
            item.last_seen_at = seen_at
            meta = dict(item.raw_meta or {})
            meta["views_raw"] = post.views_raw
            meta["tg_edited"] = post.tg_edited
            if new_quick_sig:
                meta["quick_sig"] = new_quick_sig
            item.raw_meta = meta

    def reparse_entities(self, channel: str | None = None, limit: int | None = None,
                         batch: int = 200) -> Counter:
        """Re-extracts entities (and document metadata) of stored posts from their latest snapshot.

        No network: the snapshot holds the post's original HTML block. Safe to run any number of
        times and while the daemon runs (each batch is one short transaction).
        """
        counts: Counter = Counter()
        last_id = ""
        done = 0
        while limit is None or done < limit:
            with self.Session() as s:
                newer = aliased(Snapshot)
                latest = (select(func.max(newer.version)).where(newer.item_id == Item.id)
                          .correlate(Item).scalar_subquery())
                q = (select(Item.id, Snapshot.html)
                     .join(Snapshot, Snapshot.item_id == Item.id)
                     .where(Snapshot.version == latest)
                     .where(Item.id > last_id).order_by(Item.id))
                if channel:
                    q = q.join(Source, Source.id == Item.source_id).where(Source.username == channel.lower())
                rows = s.execute(q.limit(min(batch, limit - done) if limit else batch)).all()
            if not rows:
                break
            parsed = []
            for item_id, block in rows:
                node = LexborHTMLParser(block).css_first(MESSAGE_SELECTOR)
                if node is None:
                    counts["unparseable"] += 1
                    continue
                post = parse_message(node)
                parsed.append((item_id, post, extract_entities(post)))
            with self.Session.begin() as s:
                for item_id, post, entities in parsed:
                    s.execute(delete(Entity).where(Entity.item_id == item_id))
                    s.add_all(_entity_rows(entities, item_id))
                    for e in entities:
                        counts[e.type] += 1
                    docs = {m.position: m for m in post.media if m.type == "document"}
                    if docs:
                        for row in s.scalars(select(Media).where(Media.item_id == item_id, Media.type == "document")):
                            pm = docs.get(row.position)
                            if pm is None:
                                continue
                            unsafe = is_blocked_name(pm.meta.get("file_name")) or is_blocked_mime(pm.meta.get("mime"))
                            row.status = "skipped_unsafe" if unsafe else "unavailable"
                            row.mime = pm.meta.get("mime")
                            row.size_bytes = pm.meta.get("size_bytes")
                            row.meta = {**(row.meta or {}), **pm.meta}
                            counts[f"document_{row.status}"] += 1
            counts["items"] += len(parsed)
            done += len(rows)
            last_id = rows[-1][0]
        return counts

    def _save_page(self, ctx: PageContext) -> str | None:
        """Gzipped copy of the whole page the post came from, written once per page."""
        if ctx.saved_path or ctx.page.raw is None:
            return ctx.saved_path
        ts = ctx.page.captured_at or utcnow()
        rel = Path("snapshots") / "pages" / ts.strftime("%Y/%m/%d") / (
            f"{ctx.username}_{ts.strftime('%H%M%S%f')}_{ctx.page.sha256[:12]}.html.gz"
        )
        final = self.data_dir / rel
        final.parent.mkdir(parents=True, exist_ok=True)
        tmp = final.with_suffix(".tmp")
        with gzip.open(tmp, "wb") as f:
            f.write(ctx.page.raw)
        os.replace(tmp, final)
        ctx.saved_path = rel.as_posix()
        return ctx.saved_path


def _raw_meta(post: ParsedPost) -> dict:
    return {
        "data_post": post.data_post,
        "views_raw": post.views_raw,
        "group_ids": post.group_ids,
        "tg_edited": post.tg_edited,
        "forwarded_from_url": post.forwarded_from_url,
        "link_preview": post.link_preview,
        "buttons": post.buttons,
        "reply_to": post.reply_to,
        "poll": post.poll,
        "unsupported": post.unsupported,
        "quick_sig": quick_sig(post),
    }


def _media_rows(stored: list[StoredMedia]) -> list[Media]:
    rows = []
    for sm in stored:
        pm = sm.parsed
        meta = {"kind": pm.kind, "page_url": pm.page_url, "sig": media_sig(pm), **pm.meta}
        if pm.type == "video":
            # downloadable: the preview served a file URL (the CDN link expires; page_url does not)
            meta.update(downloadable=bool(pm.url), attempts=0)
        if sm.error or pm.unavailable_reason:
            meta["reason"] = sm.error or pm.unavailable_reason
        rows.append(Media(
            type=pm.type, original_url=pm.url or pm.page_url, local_path=sm.local_path, sha256=sm.sha256,
            mime=sm.mime, size_bytes=sm.size_bytes, width=sm.width, height=sm.height,
            duration_sec=pm.duration_sec, position=pm.position, status=sm.status, meta=meta,
        ))
    return rows


def _entity_rows(entities: list[FoundEntity], item_id: str | None = None) -> list[Entity]:
    rows = [Entity(type=e.type, value=e.value, raw=e.raw, context=e.context) for e in entities]
    if item_id is not None:
        for r in rows:
            r.item_id = item_id
    return rows


def _snapshot(post: ParsedPost, stored: list[StoredMedia], chash: str, ctx: PageContext,
              page_path: str | None, version: int, item_id: str | None = None) -> Snapshot:
    state = {
        "text": post.text,
        "views": post.views,
        "author_signature": post.author_signature,
        "forwarded_from": post.forwarded_from,
        "tg_edited": post.tg_edited,
        "media": [
            {"position": sm.parsed.position, "type": sm.parsed.type, "kind": sm.parsed.kind,
             "status": sm.status, "sha256": sm.sha256, "local_path": sm.local_path,
             "original_url": sm.parsed.url or sm.parsed.page_url}
            for sm in stored
        ],
        **_extras(post),
    }
    snap = Snapshot(
        version=version, html=post.block_html, html_sha256=_sha256(post.block_html),
        captured_at=ctx.page.captured_at or utcnow(), page_url=ctx.page.url,
        page_path=page_path, page_sha256=ctx.page.sha256, content_hash=chash, state=state,
    )
    if item_id is not None:
        snap.item_id = item_id
    return snap
