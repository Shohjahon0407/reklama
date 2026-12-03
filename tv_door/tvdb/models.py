"""door2.db. Two groups of tables:

- the core contract, same shape as door 1 (sources, items, media, entities, snapshots): one item per unique
  ad creative; the core reads them read-only and writes nothing but items.analysis_status;
- the TV pipeline: programmes (EPG), ad windows, recordings, cut-bounded pieces, ad blocks, creatives and
  their airings, and the per-hour ad share.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class UTCDateTime(TypeDecorator):
    """Stores naive UTC, returns aware UTC (SQLite keeps no timezone)."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime given; all times must be timezone-aware UTC")
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc)


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------- core contract (same shape as door 1)

class Source(Base):
    """A TV channel. username = slug from channels.yaml; external_id = iTV channelId."""

    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("platform", "username", name="uq_sources_platform_username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), default="itv")
    username: Mapped[str] = mapped_column(String(64))
    title: Mapped[str | None] = mapped_column(Text)
    subscribers: Mapped[int | None] = mapped_column(Integer)
    category: Mapped[str | None] = mapped_column(String(64), default="tv")
    tier: Mapped[str | None] = mapped_column(String(16), default="high")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    external_id: Mapped[int] = mapped_column(Integer)
    stage: Mapped[int | None] = mapped_column(Integer)
    added_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Item(Base):
    """One unique ad creative, handed to the core. external_ref = "creative:<id>"."""

    __tablename__ = "items"
    __table_args__ = (
        UniqueConstraint("gate", "external_ref", name="uq_items_gate_external_ref"),
        Index("ix_items_analysis_status", "analysis_status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    gate: Mapped[str] = mapped_column(String(32), default="tv")
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"))
    external_ref: Mapped[str] = mapped_column(String(255))
    url: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text, default="")
    language_hint: Mapped[str | None] = mapped_column(String(16))
    posted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # first airing
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    content_hash: Mapped[str] = mapped_column(String(64))
    # pending, processing, done, error — the core takes its queue from here.
    analysis_status: Mapped[str] = mapped_column(String(16), default="pending")
    raw_meta: Mapped[dict] = mapped_column(JSON, default=dict)  # airings, channels, durations, programmes

    source: Mapped[Source | None] = relationship()
    media: Mapped[list[Media]] = relationship(back_populates="item", cascade="all, delete-orphan",
                                              order_by="Media.position")
    snapshots: Mapped[list[Snapshot]] = relationship(back_populates="item", cascade="all, delete-orphan",
                                                     order_by="Snapshot.version")


class Media(Base):
    __tablename__ = "media"
    __table_args__ = (Index("ix_media_item", "item_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(16))  # video, image
    original_url: Mapped[str | None] = mapped_column(Text)
    local_path: Mapped[str | None] = mapped_column(Text)  # relative to door2_data/
    sha256: Mapped[str | None] = mapped_column(String(64))
    mime: Mapped[str | None] = mapped_column(String(128))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_sec: Mapped[int | None] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="stored")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)

    item: Mapped[Item] = relationship(back_populates="media")


class Entity(Base):
    """Kept for the reader contract; TV items have none yet."""

    __tablename__ = "entities"
    __table_args__ = (Index("ix_entities_item", "item_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(32))
    value: Mapped[str] = mapped_column(Text)
    raw: Mapped[str | None] = mapped_column(Text)
    context: Mapped[str | None] = mapped_column(Text)


class Snapshot(Base):
    """A new version whenever the creative's clip changes; the core pins its analysis to the latest one."""

    __tablename__ = "snapshots"
    __table_args__ = (UniqueConstraint("item_id", "version", name="uq_snapshots_item_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    content_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[dict] = mapped_column(JSON, default=dict)

    item: Mapped[Item] = relationship(back_populates="snapshots")


# ---------------------------------------------------------------- TV pipeline

class Programme(Base):
    __tablename__ = "programmes"
    __table_args__ = (
        UniqueConstraint("source_id", "guide_id", name="uq_programmes_source_guide"),
        Index("ix_programmes_source_start", "source_id", "start_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    guide_id: Mapped[int] = mapped_column(Integer)
    title: Mapped[str | None] = mapped_column(Text)
    start_at: Mapped[datetime] = mapped_column(UTCDateTime)
    end_at: Mapped[datetime] = mapped_column(UTCDateTime)
    duration_sec: Mapped[int | None] = mapped_column(Integer)
    is_archive: Mapped[bool | None] = mapped_column(Boolean)
    age_limit: Mapped[int | None] = mapped_column(Integer)
    description: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AdWindow(Base):
    __tablename__ = "ad_windows"
    __table_args__ = (
        UniqueConstraint("source_id", "start_at", "end_at", "kind", name="uq_ad_windows_span"),
        Index("ix_ad_windows_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    start_at: Mapped[datetime] = mapped_column(UTCDateTime)
    end_at: Mapped[datetime] = mapped_column(UTCDateTime)
    kind: Mapped[str] = mapped_column(String(16))  # epg, manual, full_hour
    note: Mapped[str | None] = mapped_column(Text)
    # pending, captured, processed, failed, drm_blocked, expired (left the archive before it was recorded)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Capture(Base):
    """One recording of a window (window +- capture_pad). The raw file is deleted after processing; its
    chromaprint stays, so later recordings can still be matched against it."""

    __tablename__ = "captures"
    __table_args__ = (Index("ix_captures_source_start", "source_id", "start_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    window_id: Mapped[int | None] = mapped_column(ForeignKey("ad_windows.id"))
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    start_at: Mapped[datetime] = mapped_column(UTCDateTime)  # broadcast time of the first second
    end_at: Mapped[datetime] = mapped_column(UTCDateTime)
    mode: Mapped[str] = mapped_column(String(16), default="archive")  # archive, live
    # running, ok, failed, drm_blocked
    status: Mapped[str] = mapped_column(String(16), default="running")
    path: Mapped[str | None] = mapped_column(Text)  # relative to door2_data/; NULL once deleted
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    duration_sec: Mapped[float | None] = mapped_column(Float)
    rendition: Mapped[dict] = mapped_column(JSON, default=dict)  # chosen video/audio (no tokens)
    fingerprint: Mapped[bytes | None] = mapped_column(LargeBinary)  # raw chromaprint, uint32 LE
    cuts: Mapped[list] = mapped_column(JSON, default=list)  # seconds from start_at
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    raw_deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Block(Base):
    """An ad break: consecutive ad-length pieces between cuts with at least one repeat (or enough pieces)."""

    __tablename__ = "blocks"
    __table_args__ = (Index("ix_blocks_source_start", "source_id", "start_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    capture_id: Mapped[int] = mapped_column(ForeignKey("captures.id"))
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    start_at: Mapped[datetime] = mapped_column(UTCDateTime)
    end_at: Mapped[datetime] = mapped_column(UTCDateTime)
    pieces: Mapped[int] = mapped_column(Integer, default=0)
    repeated_pieces: Mapped[int] = mapped_column(Integer, default=0)
    method: Mapped[str] = mapped_column(String(32))  # repeat, cuts
    clip_path: Mapped[str | None] = mapped_column(Text)  # low-res evidence clip of the whole break
    clip_sha256: Mapped[str | None] = mapped_column(String(64))


class Creative(Base):
    __tablename__ = "creatives"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[bytes] = mapped_column(LargeBinary)  # of the reference airing
    duration_sec: Mapped[float] = mapped_column(Float)
    first_aired_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_aired_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    airings_count: Mapped[int] = mapped_column(Integer, default=0)
    channels_count: Mapped[int] = mapped_column(Integer, default=0)
    seen_once: Mapped[bool] = mapped_column(Boolean, default=False)  # in a block, but no repeat yet
    clip_path: Mapped[str | None] = mapped_column(Text)
    clip_sha256: Mapped[str | None] = mapped_column(String(64))
    thumb_path: Mapped[str | None] = mapped_column(Text)
    item_id: Mapped[str | None] = mapped_column(ForeignKey("items.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Airing(Base):
    __tablename__ = "airings"
    __table_args__ = (
        UniqueConstraint("source_id", "start_at", name="uq_airings_source_start"),
        Index("ix_airings_creative", "creative_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    creative_id: Mapped[int] = mapped_column(ForeignKey("creatives.id"))
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    capture_id: Mapped[int] = mapped_column(ForeignKey("captures.id"))
    block_id: Mapped[int | None] = mapped_column(ForeignKey("blocks.id"))
    start_at: Mapped[datetime] = mapped_column(UTCDateTime)
    end_at: Mapped[datetime] = mapped_column(UTCDateTime)
    ber: Mapped[float | None] = mapped_column(Float)  # match quality against the creative (None = reference)
    programme_before: Mapped[str | None] = mapped_column(Text)
    programme_after: Mapped[str | None] = mapped_column(Text)


class HourLoad(Base):
    """Ad seconds in one clock hour, measured locally from blocks. A measurement, not a verdict."""

    __tablename__ = "hour_load"
    __table_args__ = (UniqueConstraint("source_id", "hour_start", "method", name="uq_hour_load"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    hour_start: Mapped[datetime] = mapped_column(UTCDateTime)
    ad_seconds: Mapped[float] = mapped_column(Float)
    covered_seconds: Mapped[float] = mapped_column(Float)  # how much of the hour was actually recorded
    pct: Mapped[float] = mapped_column(Float)
    blocks: Mapped[int] = mapped_column(Integer, default=0)
    method: Mapped[str] = mapped_column(String(32), default="blocks")
    computed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
