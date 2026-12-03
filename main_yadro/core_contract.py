"""Shared format every door hands to the core."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Gate = Literal["telegram", "citizen_bot", "advertiser", "instagram", "tv"]


class MediaRef(BaseModel):
    type: Literal["image", "video", "document"]
    local_path: str
    sha256: str
    mime: str | None = None
    kind: str | None = None  # door-specific role, e.g. photo, video_thumb, sticker, round_video
    position: int | None = None
    meta: dict = Field(default_factory=dict)


class MissingMedia(BaseModel):
    """Media the door knows about but could not hand over as a file."""

    type: str
    kind: str | None = None
    status: str  # queued, deferred, failed, skipped, skipped_unsafe (installer/archive, never downloaded), too_large, unavailable
    reason: str | None = None
    downloadable: bool = False
    duration_sec: int | None = None
    position: int | None = None


class EntityRef(BaseModel):
    type: str
    value: str
    context: str | None = None


class CoreInput(BaseModel):
    item_id: str
    gate: Gate
    source: dict  # platform, username, title, subscribers
    url: str | None
    text: str
    media: list[MediaRef]
    entities: list[EntityRef]
    posted_at: datetime | None
    fetched_at: datetime
    evidence_snapshot_id: str
    missing_media: list[MissingMedia] = Field(default_factory=list)
    # Door-specific context that is part of the material but not of `text`: inline buttons,
    # link preview, poll, forward source, channel category, language hint.
    extras: dict = Field(default_factory=dict)
