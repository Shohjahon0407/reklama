from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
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
    """Stores naive UTC, returns aware UTC. SQLite has no timezone support, so this keeps both
    SQLite and PostgreSQL consistent."""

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


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("platform", "username", name="uq_sources_platform_username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), default="telegram")
    username: Mapped[str] = mapped_column(String(64))
    title: Mapped[str | None] = mapped_column(Text)
    subscribers: Mapped[int | None] = mapped_column(Integer)
    avatar_path: Mapped[str | None] = mapped_column(Text)
    avatar_url: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(64))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # high, control, off — written from channels.yaml as given; NULL (rows from before 0003) means off.
    tier: Mapped[str | None] = mapped_column(String(16))
    # pending (never fetched), ok, preview_disabled, not_found, error
    status: Mapped[str] = mapped_column(String(32), default="pending")
    last_error: Mapped[str | None] = mapped_column(Text)
    last_fetched_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_post_id: Mapped[int | None] = mapped_column(Integer)
    added_by: Mapped[str | None] = mapped_column(String(128))
    added_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Item(Base):
    __tablename__ = "items"
    __table_args__ = (
        UniqueConstraint("gate", "external_ref", name="uq_items_gate_external_ref"),
        Index("ix_items_source_post", "source_id", "post_id"),
        Index("ix_items_analysis_status", "analysis_status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    gate: Mapped[str] = mapped_column(String(32))
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"))
    external_ref: Mapped[str] = mapped_column(String(255))
    post_id: Mapped[int | None] = mapped_column(Integer)
    url: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text, default="")
    text_html: Mapped[str | None] = mapped_column(Text)
    language_hint: Mapped[str | None] = mapped_column(String(16))
    posted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Capture time of the current version; first capture is snapshot version 1.
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    views: Mapped[int | None] = mapped_column(Integer)
    author_signature: Mapped[str | None] = mapped_column(Text)
    forwarded_from: Mapped[str | None] = mapped_column(Text)
    is_edited: Mapped[bool] = mapped_column(Boolean, default=False)
    content_hash: Mapped[str] = mapped_column(String(64))
    # pending, processing, done, error — the core takes its queue from here.
    analysis_status: Mapped[str] = mapped_column(String(16), default="pending")
    raw_meta: Mapped[dict] = mapped_column(JSON, default=dict)
    # Set by `check-deleted` when the channel removed the post; snapshots and media are kept as evidence.
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    deleted_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    source: Mapped[Source | None] = relationship()
    media: Mapped[list[Media]] = relationship(
        back_populates="item", cascade="all, delete-orphan", order_by="Media.position"
    )
    entities: Mapped[list[Entity]] = relationship(
        back_populates="item", cascade="all, delete-orphan", order_by="Entity.id"
    )
    snapshots: Mapped[list[Snapshot]] = relationship(
        back_populates="item", cascade="all, delete-orphan", order_by="Snapshot.version"
    )


class Media(Base):
    __tablename__ = "media"
    __table_args__ = (
        Index("ix_media_item", "item_id"),
        Index("ix_media_sha256", "sha256"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(16))  # image, video, document
    original_url: Mapped[str | None] = mapped_column(Text)
    local_path: Mapped[str | None] = mapped_column(Text)  # relative to door1_data/
    sha256: Mapped[str | None] = mapped_column(String(64))
    mime: Mapped[str | None] = mapped_column(String(128))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_sec: Mapped[int | None] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer, default=0)
    # stored, too_large, unavailable, failed
    status: Mapped[str] = mapped_column(String(16), default="stored")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)

    item: Mapped[Item] = relationship(back_populates="media")


class Entity(Base):
    __tablename__ = "entities"
    __table_args__ = (
        Index("ix_entities_item", "item_id"),
        Index("ix_entities_type_value", "type", "value"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(32))
    value: Mapped[str] = mapped_column(Text)
    raw: Mapped[str | None] = mapped_column(Text)
    context: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item] = relationship(back_populates="entities")


class Snapshot(Base):
    __tablename__ = "snapshots"
    __table_args__ = (UniqueConstraint("item_id", "version", name="uq_snapshots_item_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    html: Mapped[str] = mapped_column(Text)  # the post's original HTML block
    html_sha256: Mapped[str] = mapped_column(String(64))
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    page_url: Mapped[str] = mapped_column(Text)
    page_path: Mapped[str | None] = mapped_column(Text)  # gzipped full page, relative to door1_data/
    page_sha256: Mapped[str | None] = mapped_column(String(64))  # sha256 of the uncompressed page
    content_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[dict] = mapped_column(JSON, default=dict)  # text + media of this version

    item: Mapped[Item] = relationship(back_populates="snapshots")


class FetchRun(Base):
    __tablename__ = "fetch_runs"
    __table_args__ = (Index("ix_fetch_runs_cycle", "cycle_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cycle_id: Mapped[str] = mapped_column(String(36))
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"))
    username: Mapped[str | None] = mapped_column(String(64))
    mode: Mapped[str] = mapped_column(String(32))  # run-once, daemon, backfill
    # running, ok, partial, error, skipped, aborted
    status: Mapped[str] = mapped_column(String(16), default="running")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    pages_fetched: Mapped[int] = mapped_column(Integer, default=0)
    new_count: Mapped[int] = mapped_column(Integer, default=0)
    edited_count: Mapped[int] = mapped_column(Integer, default=0)
    unchanged_count: Mapped[int] = mapped_column(Integer, default=0)
    media_stored: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list] = mapped_column(JSON, default=list)


class ScanCycle(Base):
    __tablename__ = "scan_cycles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    mode: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    # A queued or running manual request owns this unique key until it finishes.
    request_key: Mapped[str | None] = mapped_column(String(16), unique=True)
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    channel: Mapped[str | None] = mapped_column(String(64))
    total_channels: Mapped[int] = mapped_column(Integer, default=0)
    checked_channels: Mapped[int] = mapped_column(Integer, default=0)
    active_posts: Mapped[int] = mapped_column(Integer, default=0)
    new_posts: Mapped[int] = mapped_column(Integer, default=0)
    failed_channels: Mapped[int] = mapped_column(Integer, default=0)
