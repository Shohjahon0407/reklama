from __future__ import annotations

import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

DOOR_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = DOOR_ROOT / "config"
SETTINGS_PATH = CONFIG_DIR / "settings.yaml"
CHANNELS_PATH = CONFIG_DIR / "channels.yaml"
WINDOWS_PATH = CONFIG_DIR / "ad_windows.yaml"


def resolve_path(value: str | os.PathLike, base: Path = DOOR_ROOT) -> Path:
    p = Path(value).expanduser()
    if not p.is_absolute():
        p = base / p
    return p.resolve()


class HttpSettings(BaseModel):
    timeout_sec: float = 30
    max_retries: int = 3
    backoff_base_sec: float = 2
    min_interval_sec: float = 1.0


class EpgSettings(BaseModel):
    days_back: int = 7
    days_forward: int = 1


class WindowSettings(BaseModel):
    pad_before_sec: int = 240
    pad_after_sec: int = 240
    merge_gap_sec: int = 60
    archive_delay_min: int = 20
    capture_pad_sec: int = 30


class CaptureSettings(BaseModel):
    max_height: int = 480
    audio_langs: list[str] = Field(default_factory=lambda: ["uzb", "uz", "rus"])
    timeout_factor: float = 3
    min_free_gb: float = 10
    keep_raw: bool = False
    parallel: int = 2

    @property
    def min_free_bytes(self) -> int:
        return int(self.min_free_gb * 1024 ** 3)


class SegmentSettings(BaseModel):
    black_min_sec: float = 0.08
    black_pix_th: float = 0.10
    black_pic_th: float = 0.98
    silence_db: float = -45
    silence_min_sec: float = 0.12
    cut_merge_sec: float = 0.6


class AdSettings(BaseModel):
    min_sec: float = 4
    max_sec: float = 90
    block_min_pieces: int = 3


class FingerprintSettings(BaseModel):
    ber_threshold: float = 0.15
    cluster_ber: float = 0.20
    min_match_sec: float = 4
    smooth_items: int = 12
    min_hits: int = 3
    max_value_occurrences: int = 40
    match_days: int = 7


class ClipSettings(BaseModel):
    height: int = 360
    crf: int = 30
    audio_kbps: int = 64


class Channel(BaseModel):
    channel_id: int
    slug: str
    title: str
    enabled: bool = False
    stage: int | None = None
    note: str | None = None


class ManualWindow(BaseModel):
    channel: str
    date: date
    start: str  # HH:MM local
    end: str
    kind: str = "manual"  # manual, full_hour
    note: str | None = None


class Settings(BaseModel):
    data_dir: Path
    database_url: str | None = None
    env_file: Path | None = None
    timezone_offset_sec: int = 18000
    user_agent: str = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/131.0.0.0 Safari/537.36")
    http: HttpSettings = Field(default_factory=HttpSettings)
    epg: EpgSettings = Field(default_factory=EpgSettings)
    windows: WindowSettings = Field(default_factory=WindowSettings)
    capture: CaptureSettings = Field(default_factory=CaptureSettings)
    segment: SegmentSettings = Field(default_factory=SegmentSettings)
    ads: AdSettings = Field(default_factory=AdSettings)
    fingerprint: FingerprintSettings = Field(default_factory=FingerprintSettings)
    clips: ClipSettings = Field(default_factory=ClipSettings)

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{self.data_dir / 'door2.db'}"

    @property
    def tz(self) -> timezone:
        return timezone(timedelta(seconds=self.timezone_offset_sec))

    @property
    def capture_dir(self) -> Path:
        return self.data_dir / "capture"

    @property
    def clips_dir(self) -> Path:
        return self.data_dir / "clips"

    @property
    def blocks_dir(self) -> Path:
        return self.data_dir / "blocks"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def session_path(self) -> Path:
        return self.data_dir / ".itv_session"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.capture_dir, self.clips_dir, self.blocks_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

    def local_dt(self, day: date, hhmm: str) -> datetime:
        h, m = (int(x) for x in hhmm.split(":"))
        return datetime.combine(day, time(h, m), tzinfo=self.tz).astimezone(timezone.utc)


def load_settings(path: str | os.PathLike | None = None, **overrides) -> Settings:
    settings_path = Path(path or os.environ.get("DOOR2_SETTINGS") or SETTINGS_PATH)
    raw: dict = {}
    if settings_path.exists():
        raw = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
    raw = {k: v for k, v in raw.items() if v is not None}
    raw["data_dir"] = resolve_path(os.environ.get("DOOR2_DATA_DIR") or raw.get("data_dir") or "../main_yadro/door2_data")
    if os.environ.get("DOOR2_DATABASE_URL"):
        raw["database_url"] = os.environ["DOOR2_DATABASE_URL"]
    if raw.get("env_file"):
        raw["env_file"] = resolve_path(raw["env_file"])
    raw.update(overrides)
    return Settings(**raw)


def load_channels(path: str | os.PathLike | None = None) -> list[Channel]:
    p = Path(path or CHANNELS_PATH)
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    channels = [Channel(**c) for c in raw.get("channels") or []]
    slugs = [c.slug for c in channels]
    if len(slugs) != len(set(slugs)):
        raise ValueError(f"{p}: duplicate slugs")
    return channels


def load_manual_windows(path: str | os.PathLike | None = None) -> list[ManualWindow]:
    p = Path(path or WINDOWS_PATH)
    if not p.exists():
        return []
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    out = []
    for w in raw.get("windows") or []:
        w = ManualWindow(**w)
        if w.kind not in ("manual", "full_hour"):
            raise ValueError(f"{p}: kind must be manual or full_hour, got {w.kind!r}")
        out.append(w)
    return out
