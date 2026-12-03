from __future__ import annotations

import os
from functools import cached_property
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

DOOR_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = DOOR_ROOT / "config"
SETTINGS_PATH = CONFIG_DIR / "settings.yaml"
CHANNELS_PATH = CONFIG_DIR / "channels.yaml"


def resolve_path(value: str | os.PathLike, base: Path = DOOR_ROOT) -> Path:
    p = Path(value).expanduser()
    if not p.is_absolute():
        p = base / p
    return p.resolve()


class HttpSettings(BaseModel):
    timeout_sec: float = 30
    max_concurrency: int = 3
    max_retries: int = 5
    backoff_base_sec: float = 2
    backoff_max_sec: float = 120


class DelaySettings(BaseModel):
    between_channels_sec: tuple[float, float] = (2, 5)
    between_pages_sec: tuple[float, float] = (1, 2.5)


class DepthSettings(BaseModel):
    max_posts: int = 500
    max_days: int | None = 30


class MediaSettings(BaseModel):
    download: bool = True
    max_mb: float = 50  # images and other files; videos have their own limit
    timeout_sec: float = 60  # wall-clock limit for one file, retries included
    min_free_gb: float = 10  # below this, media downloads stop; text and snapshots go on

    @property
    def max_bytes(self) -> int:
        return int(self.max_mb * 1024 * 1024)

    @property
    def min_free_bytes(self) -> int:
        return int(self.min_free_gb * 1024 ** 3)


class VideoSettings(BaseModel):
    max_mb: float = 20  # bigger videos are kept as link + cover with status "deferred"
    timeout_sec: float = 300
    max_attempts: int = 2  # after this many failed/timed-out tries a video becomes "deferred"
    budget_minutes: float = 10  # time per cycle for the video queue; the rest waits for the next one

    @property
    def max_bytes(self) -> int:
        return int(self.max_mb * 1024 * 1024)


class TierSettings(BaseModel):
    """Channel tiers (channels.yaml `tier:`): high every cycle, control at most once per interval, off never."""

    control_interval_hours: float = 6


class DaemonSettings(BaseModel):
    interval_minutes: float = 15


class DeletedSettings(BaseModel):
    """check-deleted: are posts the core rated risky still on their channel (t.me/<channel>/<id>?embed=1)."""

    interval_sec: float = 3  # between requests
    max_per_run: int = 100  # look-ups per run
    recheck_hours: float = 24  # a post checked more recently is skipped unless --force
    max_consecutive_errors: int = 3  # HTTP/network failures in a row end the run (0: never)


class Settings(BaseModel):
    model_config = {"arbitrary_types_allowed": True}

    data_dir: Path
    database_url: str | None = None
    user_agent: str = "door1-telegram-parser/0.1"
    http: HttpSettings = Field(default_factory=HttpSettings)
    delays: DelaySettings = Field(default_factory=DelaySettings)
    backfill: DepthSettings = Field(default_factory=DepthSettings)
    deep_backfill: DepthSettings = Field(
        default_factory=lambda: DepthSettings(max_posts=3000, max_days=365)
    )
    media: MediaSettings = Field(default_factory=MediaSettings)
    videos: VideoSettings = Field(default_factory=VideoSettings)
    daemon: DaemonSettings = Field(default_factory=DaemonSettings)
    tiers: TierSettings = Field(default_factory=TierSettings)
    deleted: DeletedSettings = Field(default_factory=DeletedSettings)
    log_level: str = "INFO"
    channels_path: Path = CHANNELS_PATH

    @cached_property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{self.data_dir / 'door1.db'}"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def snapshots_dir(self) -> Path:
        return self.data_dir / "snapshots"

    @property
    def actions_log(self) -> Path:
        return self.logs_dir / "actions.log"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.media_dir, self.snapshots_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)


def load_settings(path: str | os.PathLike | None = None, **overrides) -> Settings:
    settings_path = Path(path or os.environ.get("DOOR1_SETTINGS") or SETTINGS_PATH)
    raw: dict = {}
    if settings_path.exists():
        raw = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
    raw = {k: v for k, v in raw.items() if v is not None}

    data_dir = os.environ.get("DOOR1_DATA_DIR") or raw.get("data_dir") or "../main_yadro/door1_data"
    raw["data_dir"] = resolve_path(data_dir)

    db_url = os.environ.get("DOOR1_DATABASE_URL")
    if db_url:
        raw["database_url"] = db_url

    if "channels_path" in raw:
        raw["channels_path"] = resolve_path(raw["channels_path"])

    raw.update(overrides)
    return Settings(**raw)
