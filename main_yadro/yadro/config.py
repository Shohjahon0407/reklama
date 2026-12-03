from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

YADRO_ROOT = Path(__file__).resolve().parent.parent  # main_yadro/
SETTINGS_PATH = YADRO_ROOT / "settings.yaml"
ENV_PATH = YADRO_ROOT / ".env"
DEMO_ROOT = YADRO_ROOT.parent / "demo_data"
# DATA_ROOT=<folder with door1_data/, core_data/, knowledge/> switches the core to that folder, read-only
# (a demo snapshot): no migrations, no writes, no network.
DATA_ROOT_ENV = "DATA_ROOT"


def resolve_path(value: str | os.PathLike, base: Path = YADRO_ROOT) -> Path:
    p = Path(value).expanduser()
    return (p if p.is_absolute() else base / p).resolve()


class StageModel(BaseModel):
    model: str
    thinking_level: str | None = None
    max_output_tokens: int = 4096
    timeout_sec: float = 120
    fallback_model: str | None = None


class LLMSettings(BaseModel):
    provider: str = "gemini"
    max_concurrency: int = 4
    max_retries: int = 4
    backoff_base_sec: float = 2
    backoff_max_sec: float = 60
    temperature: float | None = None
    stages: dict[str, StageModel] = Field(default_factory=dict)
    rpm: dict[str, float] = Field(default_factory=dict)  # model -> max requests per minute (client side)

    def stage(self, name: str) -> StageModel:
        try:
            return self.stages[name]
        except KeyError:
            raise KeyError(f"settings.yaml: llm.stages.{name} is not configured") from None


class AishaSettings(BaseModel):
    base_url: str = "https://back.aisha.group"
    sync_max_sec: float = 60
    poll_interval_sec: float = 5
    timeout_sec: float = 600


class GeminiSTTSettings(BaseModel):
    model: str = "gemini-3.5-flash-lite"
    language_codes: list[str] = Field(default_factory=lambda: ["uz-UZ", "ru-RU"])
    timeout_sec: float = 600


class VoiceLabSTTSettings(BaseModel):
    base_url: str = "https://api.voicelab.uz"
    timeout_sec: float = 600


class STTSettings(BaseModel):
    providers: list[str] = Field(default_factory=lambda: ["aisha", "gemini"])
    aisha: AishaSettings = Field(default_factory=AishaSettings)
    gemini: GeminiSTTSettings = Field(default_factory=GeminiSTTSettings)
    voicelab: VoiceLabSTTSettings = Field(default_factory=VoiceLabSTTSettings)


class Price(BaseModel):
    input: float = 0.0
    output: float = 0.0
    cached_input: float | None = None
    per_minute: float | None = None


class QueueSettings(BaseModel):
    batch_size: int = 20
    concurrency: int = 4
    max_attempts: int = 3
    backoff_minutes: list[float] = Field(default_factory=lambda: [5, 30])
    stale_minutes: float = 30
    video_wait_minutes: float = 120
    item_timeout_sec: float = 900
    provider_error_streak: int = 3


class BudgetSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    max_cost_usd_per_run: float = Field(5.0, validation_alias=AliasChoices("max_cost_usd_per_run", "max_usd_per_run"))
    max_cost_usd_per_day: float = 10.0  # all runs together, UTC day, from api_calls
    reprocess_confirm_usd: float = 1.0
    backlog_threshold: int = 200  # run-once --limit above this needs --max-cost and --yes

    @property
    def max_usd_per_run(self) -> float:
        return self.max_cost_usd_per_run


class RegistrySettings(BaseModel):
    name_match: float = 92.0  # rapidfuzz token_set_ratio (0-100) that counts as a name match
    name_candidate: float = 80.0  # reported as a candidate below the match threshold
    ambiguous_margin: float = 3.0  # two different entities within this many points -> ambiguous
    timeout_sec: float = 60.0
    min_interval_sec: float = 1.0  # between requests to the same host when fetching


class EvidenceSettings(BaseModel):
    risk_levels: list[str] = Field(default_factory=lambda: ["high", "medium"])
    max_media_mb: float = 200.0  # per package; larger media are listed in the manifest but not copied


class DigestSettings(BaseModel):
    timeout_sec: float = 30.0


class GatingSettings(BaseModel):
    min_ad_confidence: float = 0.5


class AnalysisSettings(BaseModel):
    mode: Literal["full", "minimal"] = "full"
    # Per-gate override. Minimal mode screens the post text locally; a TV spot has no text (its content is the
    # audio and the frames), so for gate tv minimal would check nothing.
    mode_by_gate: dict[str, Literal["full", "minimal"]] = Field(default_factory=lambda: {"tv": "full"})
    minimal_min_severity: Literal["high", "medium"] = "high"
    minimal_legal_stage: str = "legal"
    quota_retry_minutes: int = Field(60, gt=0)

    def mode_for(self, gate: str) -> str:
        return self.mode_by_gate.get(gate, self.mode)


class VerifySettings(BaseModel):
    fuzzy_threshold: float = 90
    min_fuzzy_len: int = 12
    min_part_len: int = 3


class TriageSettings(BaseModel):
    enabled: bool = True
    control_pct: int = Field(5, ge=0, le=100)  # share of skipped items that still run in full


class PolicySettings(BaseModel):
    """Channel tier policy (sources.tier at the door): which pending posts are analysed at all."""

    control_sample_pct: int = Field(10, ge=0, le=100)  # control channels: sha256(item_id) % 100 < this
    enforce_on_claim: bool = True  # the queue skips excluded posts as it claims (False: only `policy apply`)


class FunnelSettings(BaseModel):
    probe_limit: int = 30  # probes per run
    probe_interval_sec: float = 3.0  # pause between requests to t.me
    probe_cache_days: int = 7
    risk_window_days: int = 30
    timeout_sec: float = 20.0


class ScoringSettings(BaseModel):
    weights: dict[str, float] = Field(default_factory=lambda: {"high": 3, "medium": 2, "low": 1, "info": 0})
    thresholds: dict[str, float] = Field(default_factory=lambda: {"high": 2.1, "medium": 1.2, "low": 0.5})


class ImageSettings(BaseModel):
    max_px: int = 1568


class VideoSettings(BaseModel):
    max_frames: int = 5
    scene_threshold: float = 0.3
    min_gap_sec: float = 1.5
    frame_max_px: int = 768
    ffmpeg_timeout_sec: float = 180


class DoorSettings(BaseModel):
    data_dir: Path | None = None
    database_url: str | None = None


class Settings(BaseModel):
    model_config = {"arbitrary_types_allowed": True}

    core_db_url: str | None = None
    core_data_dir: Path
    knowledge_dir: Path
    doors: dict[str, DoorSettings] = Field(default_factory=dict)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    stt: STTSettings = Field(default_factory=STTSettings)
    prices: dict[str, Price] = Field(default_factory=dict)
    queue: QueueSettings = Field(default_factory=QueueSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    gating: GatingSettings = Field(default_factory=GatingSettings)
    analysis: AnalysisSettings = Field(default_factory=AnalysisSettings)
    triage: TriageSettings = Field(default_factory=TriageSettings)
    funnel: FunnelSettings = Field(default_factory=FunnelSettings)
    policy: PolicySettings = Field(default_factory=PolicySettings)
    registries: RegistrySettings = Field(default_factory=RegistrySettings)
    evidence: EvidenceSettings = Field(default_factory=EvidenceSettings)
    digest: DigestSettings = Field(default_factory=DigestSettings)
    read_only: bool = False  # set by DATA_ROOT: a snapshot that must not be modified
    verify: VerifySettings = Field(default_factory=VerifySettings)
    scoring: ScoringSettings = Field(default_factory=ScoringSettings)
    image: ImageSettings = Field(default_factory=ImageSettings)
    video: VideoSettings = Field(default_factory=VideoSettings)
    log_level: str = "INFO"

    @property
    def db_url(self) -> str:
        if self.core_db_url:
            return self.core_db_url
        path = self.core_data_dir / "core.db"
        if self.read_only:
            return f"sqlite:///file:{path}?mode=ro&uri=true"
        return f"sqlite:///{path}"

    @property
    def evidence_dir(self) -> Path:
        return self.core_data_dir / "evidence"

    @property
    def reports_dir(self) -> Path:
        return self.core_data_dir / "reports"

    @property
    def digests_dir(self) -> Path:
        return self.core_data_dir / "digests"

    @property
    def eval_dir(self) -> Path:
        return self.knowledge_dir.parent / "eval"

    @property
    def frames_dir(self) -> Path:
        return self.core_data_dir / "frames"

    @property
    def lex_cache_dir(self) -> Path:
        return self.core_data_dir / "lex_cache"

    @property
    def logs_dir(self) -> Path:
        return self.core_data_dir / "logs"

    def door(self, gate: str) -> DoorSettings:
        return self.doors.get(gate) or DoorSettings()

    def door_kwargs(self, gate: str) -> dict:
        d = self.door(gate)
        return {"data_dir": d.data_dir, "database_url": d.database_url}

    def ensure_dirs(self) -> None:
        if self.read_only:
            return
        for d in (self.core_data_dir, self.frames_dir, self.lex_cache_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)


def load_env() -> None:
    # Real environment variables win over .env.
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=False)


def load_settings(path: str | os.PathLike | None = None, **overrides) -> Settings:
    load_env()
    settings_path = Path(path or os.environ.get("YADRO_SETTINGS") or SETTINGS_PATH)
    raw: dict = {}
    if settings_path.exists():
        raw = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
    raw = {k: v for k, v in raw.items() if v is not None}
    raw["core_data_dir"] = resolve_path(raw.get("core_data_dir") or "core_data")
    raw["knowledge_dir"] = resolve_path(raw.get("knowledge_dir") or "knowledge")
    if os.environ.get("YADRO_CORE_DB_URL"):
        raw["core_db_url"] = os.environ["YADRO_CORE_DB_URL"]
    doors = {}
    for gate, d in (raw.get("doors") or {}).items():
        d = dict(d or {})
        if d.get("data_dir"):
            d["data_dir"] = resolve_path(d["data_dir"])
        else:
            d.pop("data_dir", None)
        doors[gate] = d
    raw["doors"] = doors
    data_root = os.environ.get(DATA_ROOT_ENV)
    if data_root:
        root = Path(data_root).expanduser().resolve()
        raw["core_data_dir"] = root / "core_data"
        raw["knowledge_dir"] = root / "knowledge"
        # An explicit URL, or the reader would follow DOOR1_DATABASE_URL to the live door1.db.
        raw["doors"] = {"telegram": {"data_dir": root / "door1_data",
                                     "database_url": f"sqlite:///{root / 'door1_data' / 'door1.db'}"}}
        raw["core_db_url"] = None
        raw["read_only"] = True
    raw.update(overrides)
    return Settings(**raw)
