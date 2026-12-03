"""door2.db opening and channel sync."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tv.settings import Channel, Settings
from tvdb.models import Source
from tvdb.session import make_engine, make_session_factory, upgrade_db


@dataclass
class Db:
    engine: object
    Session: sessionmaker


def open_db(settings: Settings) -> Db:
    settings.ensure_dirs()
    upgrade_db(settings.db_url)
    engine = make_engine(settings.db_url)
    return Db(engine, make_session_factory(engine))


def sync_sources(Session: sessionmaker, channels: list[Channel]) -> dict[str, Source]:
    """channels.yaml -> sources (by slug). A channel removed from the file is deactivated, never deleted."""
    with Session.begin() as s:
        existing = {src.username: src for src in s.scalars(select(Source).where(Source.platform == "itv"))}
        seen = set()
        for c in channels:
            src = existing.get(c.slug)
            if src is None:
                src = Source(platform="itv", username=c.slug, external_id=c.channel_id)
                s.add(src)
                existing[c.slug] = src
            src.title = c.title
            src.external_id = c.channel_id
            src.is_active = c.enabled
            src.stage = c.stage
            src.category = "tv"
            src.tier = "high" if c.enabled else "off"
            seen.add(c.slug)
        for slug, src in existing.items():
            if slug not in seen:
                src.is_active = False
                src.tier = "off"
        s.flush()
        for src in existing.values():
            s.expunge(src)
    return existing


def active_sources(Session: sessionmaker, only: str | None = None) -> list[Source]:
    with Session() as s:
        q = select(Source).where(Source.platform == "itv", Source.is_active.is_(True)).order_by(Source.id)
        if only:
            q = q.where(Source.username == only)
        rows = list(s.scalars(q))
        for r in rows:
            s.expunge(r)
        return rows
