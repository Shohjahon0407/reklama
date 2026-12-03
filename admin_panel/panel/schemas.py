"""Shapes the data layer returns. The JSON API serves them as they are and the HTML pages render
them, so a later (inspector / judges) interface can be built on the same API."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

Light = Literal["green", "yellow", "red", "grey"]


class CoreInfo(BaseModel):
    available: bool
    message: str | None = None  # why core data is missing, in Uzbek
    warning: str | None = None
    revision: str | None = None  # core.db Alembic revision


# --- status ---------------------------------------------------------------------------------


class CycleInfo(BaseModel):
    cycle_id: str
    mode: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    last_activity_at: datetime | None = None
    running: bool = False
    duration_sec: float | None = None
    channels: int = 0
    new_count: int = 0
    edited_count: int = 0
    error_runs: int = 0
    error_count: int = 0


class ProcessStatus(BaseModel):
    name: str
    light: Light
    message: str
    pid: int | None = None
    lock_checked: bool = True  # False when /proc/locks is not available
    last_activity_at: datetime | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class DiskStatus(BaseModel):
    path: str
    free_bytes: int
    total_bytes: int
    light: Light


class Counters(BaseModel):
    new_posts_today: int = 0
    new_posts_total: int = 0
    edits_today: int = 0
    edits_total: int = 0
    queue: dict[str, int] = Field(default_factory=dict)
    videos: dict[str, int] = Field(default_factory=dict)
    analysed_total: int | None = None
    ads_today: int | None = None
    ads_total: int | None = None
    flagged_today: int | None = None  # items whose current analysis has any violation signal
    flagged_total: int | None = None
    flagged_verified_total: int | None = None  # ... with at least one verified quote
    out_of_scope_total: int | None = None  # current analyses left out of the numbers above (scope out_of_scope)
    needs_review_total: int | None = None  # core 0003: current analyses waiting for an inspector
    confirmed_total: int | None = None  # core 0003: items with a confirmed violation signal
    deleted_total: int | None = None  # door 0002: posts found deleted by their channel
    risk: dict[str, int] = Field(default_factory=dict)
    violation_categories: dict[str, int] = Field(default_factory=dict)
    cost_today_usd: float | None = None
    cost_total_usd: float | None = None
    tokens_today: int | None = None
    tokens_total: int | None = None


class Event(BaseModel):
    at: datetime
    kind: Literal["new_post", "edit", "analysis_done", "analysis_error", "parser_error"]
    title: str
    detail: str | None = None
    link: str | None = None


class ScanInfo(BaseModel):
    id: str
    mode: str
    status: str
    channel: str | None
    requested_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    total_channels: int
    checked_channels: int
    failed_channels: int
    active_posts: int
    new_posts: int


class HomeActivityOut(BaseModel):
    tv: int | None
    telegram: int | None


class StatusOut(BaseModel):
    generated_at: datetime
    sandbox: bool
    demo_created_at: datetime | None = None  # DATA_ROOT snapshot: "now" for the counters
    core: CoreInfo
    parser: ProcessStatus
    yadro: ProcessStatus
    disk: DiskStatus | None
    last_cycle: CycleInfo | None
    counters: Counters
    events: list[Event]
    scan: ScanInfo | None = None
    manual_scan_queued: bool = False
    scan_available: bool = False
    ads_channels_today: int | None = None
    confirmed_channels_today: int | None = None
    analysing_now: int = 0


# --- channels -------------------------------------------------------------------------------


class ChannelRow(BaseModel):
    id: int
    username: str
    title: str | None
    subscribers: int | None
    category: str | None
    status: str
    last_error: str | None
    is_active: bool
    tier: str | None = None  # door 0003: high, control, off (NULL in the table counts as off)
    last_fetched_at: datetime | None
    last_post_id: int | None
    added_by: str | None
    added_at: datetime | None
    total_posts: int
    posts_24h: int
    last_posted_at: datetime | None
    analysed: int | None = None
    ads: int | None = None
    ad_share: float | None = None
    violation_signals: int | None = None
    scope: str | None = None  # core's source_scope: uz, out_of_scope, unknown
    scope_reasons: list[str] = Field(default_factory=list)
    uz_score: float | None = None
    foreign_score: float | None = None
    avatar_url: str | None = None

    @property
    def telegram_url(self) -> str:
        return f"https://t.me/{self.username}"


class ChannelsOut(BaseModel):
    core: CoreInfo
    channels: list[ChannelRow]


# --- items ----------------------------------------------------------------------------------


class MediaOut(BaseModel):
    id: int
    type: str
    kind: str | None
    status: str
    position: int
    url: str | None  # served by the panel (/media/...) when the file is stored
    original_url: str | None
    page_url: str | None
    mime: str | None
    size_bytes: int | None
    width: int | None
    height: int | None
    duration_sec: int | None
    sha256: str | None
    reason: str | None
    downloadable: bool | None
    attempts: int | None
    thumb_of_position: int | None
    missing: bool = False  # stored, but the file is not in this demo snapshot


class AnalysisBrief(BaseModel):
    id: int
    is_ad: bool | None
    ad_confidence: float | None
    risk_level: str | None
    categories: list[str]
    violations: int
    verified_violations: int
    finished_at: datetime | None
    snapshot_id: str | None
    stale: bool = False  # made for an older snapshot of the post
    scope: str | None = None
    triage_tier: str | None = None
    precedents: int = 0  # precedent hits ("ilgari jarimaga tortilgan")
    needs_review: bool | None = None
    summary_uz: str | None = Field(default=None, exclude=True)
    review_reasons: list[str] = Field(default_factory=list, exclude=True)


class FeedMessage(BaseModel):
    text: str
    text_html: str | None
    raw_meta: dict
    forwarded_from: str | None
    author_signature: str | None


class ItemRow(BaseModel):
    id: str
    external_ref: str
    url: str | None
    channel: str | None
    channel_title: str | None
    posted_at: datetime | None
    fetched_at: datetime | None
    text_preview: str
    is_edited: bool
    analysis_status: str
    views: int | None
    media: list[MediaOut] = Field(default_factory=list)
    analysis: AnalysisBrief | None = None
    deleted_at: datetime | None = None
    message: FeedMessage | None = Field(default=None, exclude=True)  # HTML feed only


class ItemFilters(BaseModel):
    channel: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    status: str | None = None
    risk: str | None = None
    category: str | None = None
    only_ads: bool = False
    only_violations: bool = False
    only_edited: bool = False
    q: str | None = None
    sort: Literal["fetched", "posted"] = "fetched"
    all_scopes: bool = False  # analysis filters also match analyses the core marked out_of_scope
    needs_review: bool = False  # current analysis waits for an inspector (core 0003)
    only_deleted: bool = False  # found deleted by the channel (door 0002)
    completed: bool = Field(default=False, exclude=True)  # HTML Sources view
    analysis_since: datetime | None = Field(default=None, exclude=True)
    analysis_before: datetime | None = Field(default=None, exclude=True)
    capture_day: date | None = Field(default=None, exclude=True)

    @property
    def needs_core(self) -> bool:
        return bool(self.risk or self.category or self.only_ads or self.only_violations or self.needs_review
                    or self.completed or self.analysis_since)


class ItemPage(BaseModel):
    core: CoreInfo
    filters: ItemFilters
    items: list[ItemRow]
    total: int
    page: int
    per_page: int
    pages: int
    cursor: str | None = None  # for auto-refresh: "<fetched_at>|<id>" of the newest row
    ignored_filters: list[str] = Field(default_factory=list)


class EntityOut(BaseModel):
    type: str
    value: str
    raw: str | None
    context: str | None


class DiffPart(BaseModel):
    op: Literal["equal", "insert", "delete"]
    text: str


class SnapshotOut(BaseModel):
    id: int
    version: int
    captured_at: datetime | None
    page_url: str | None
    page_path: str | None
    page_sha256: str | None
    html_sha256: str
    content_hash: str
    html: str
    text: str | None
    state_media: list[dict] = Field(default_factory=list)
    diff: list[DiffPart] | None = None  # against the previous version


class ChunkOut(BaseModel):
    id: int
    ord: int
    source_id: str
    kind: str
    text: str
    visual_description: str | None
    language: str | None
    media_sha256: str | None
    frame_index: int | None
    media_url: str | None = None  # the image this chunk was read from, when stored at the door


class SourceRefOut(BaseModel):
    ref: str
    label: str
    url: str | None
    verified_now: bool | None  # None: unknown source


class ViolationOut(BaseModel):
    id: int
    rule_id: str
    rule_title: str | None
    category: str
    severity: str
    severity_base: str | None
    confidence: float
    explanation: str | None
    evidence_quote: str
    evidence_source: str | None
    matched_source: str | None
    verified_evidence: bool
    match_method: str | None
    match_score: float | None
    match_start: int | None
    match_end: int | None
    matched_text: str | None
    source_refs: list[SourceRefOut]
    source_verified: bool
    fine_ref: SourceRefOut | None
    registry_check_ids: list[int]
    # core 0003; None on both = an analysis made before v3
    needs_review: bool | None = None
    confirmed: bool | None = None


class RegistryCheckOut(BaseModel):
    id: int
    entity_type: str
    entity_value: str
    registry: str
    matched: bool
    match_method: str | None
    score: float | None
    details: dict
    # core 0003; result None = a check stored before v3 (only `matched` is known)
    result: str | None = None  # match, no_match, ambiguous, not_applicable, expired
    key_type: str | None = None
    confidence: float | None = None
    needs_review: bool | None = None
    service: str | None = None
    matched_row: dict | None = None
    registry_fetched_at: str | None = None
    registry_sha256: str | None = None


class EvidenceOut(BaseModel):
    """One evidence_index row. Package files are per post: a rebuild replaces the zip, so only the newest
    row of a zip_path describes the file on disk (current); older rows are history."""
    id: int
    analysis_id: int
    item_id: str
    created_at: datetime | None
    path: str
    zip_path: str
    zip_sha256: str
    manifest_sha256: str
    size_bytes: int
    files: int
    risk_level: str | None
    post_deleted: bool | None
    current: bool
    external_ref: str | None = None
    zip_present: bool = False
    zip_bytes: int | None = None
    sha_ok: bool | None = None  # None: not checked (file missing or not current)


class ApiCallOut(BaseModel):
    id: int
    stage: str
    provider: str
    model: str
    status: str
    from_cache: bool
    tokens_in: int
    tokens_out: int
    thinking_tokens: int
    cost_usd: float
    duration_ms: int | None
    error: str | None
    created_at: datetime | None


class AnalysisOut(BaseModel):
    id: int
    item_id: str
    gate: str
    evidence_snapshot_id: str | None
    trigger: str
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    is_ad: bool | None
    ad_confidence: float | None
    categories: list[str]
    advertiser_guess: str | None
    risk_level: str | None
    risk_score: float | None
    summary_uz: str | None
    combined_text: str | None
    language_stats: dict
    media_not_analyzed: bool
    media_gaps: list
    prefilter: dict
    candidate_rules: list
    dropped_violations: list
    stages: dict
    rules_version: str | None
    pipeline_version: str | None
    models: dict
    cost_usd: float
    tokens_in: int
    tokens_out: int
    cache_read_tokens: int
    duration_ms: int | None
    error: str | None
    triage_tier: str | None = None  # skip, cheap, full (core migration 0002)
    triage_score: int | None = None
    triage_reasons: list[str] = Field(default_factory=list)
    triage_control: bool | None = None  # a skip run in full as a control sample
    scope: str | None = None  # uz, out_of_scope, unknown
    precedent_hits: list[dict] = Field(default_factory=list)
    needs_review: bool | None = None  # core 0003
    review_reasons: list[str] = Field(default_factory=list)
    advertiser: dict | None = None  # {name, type, license_claimed, license_text, service}
    evidence: list[EvidenceOut] = Field(default_factory=list)
    chunks: list[ChunkOut] = Field(default_factory=list)
    violations: list[ViolationOut] = Field(default_factory=list)
    registry_checks: list[RegistryCheckOut] = Field(default_factory=list)
    api_calls: list[ApiCallOut] = Field(default_factory=list)
    stale: bool = False


class QueueStateOut(BaseModel):
    attempts: int
    last_error: str | None
    claimed_at: datetime | None
    next_attempt_at: datetime | None
    snapshot_id: str | None
    last_analysis_id: int | None


class ItemDetail(BaseModel):
    id: str
    gate: str
    external_ref: str
    post_id: int | None
    url: str | None
    channel: str | None
    channel_title: str | None
    channel_category: str | None
    text: str
    text_html: str | None
    language_hint: str | None
    posted_at: datetime | None
    fetched_at: datetime | None
    last_seen_at: datetime | None
    views: int | None
    author_signature: str | None
    forwarded_from: str | None
    deleted_at: datetime | None = None
    deleted_checked_at: datetime | None = None
    is_edited: bool
    content_hash: str
    analysis_status: str
    raw_meta: dict
    media: list[MediaOut]
    entities: list[EntityOut]
    snapshots: list[SnapshotOut]
    core: CoreInfo
    analyses: list[AnalysisOut] = Field(default_factory=list)
    queue_state: QueueStateOut | None = None

    @property
    def latest_snapshot_id(self) -> int | None:
        return self.snapshots[-1].id if self.snapshots else None


# --- violations -----------------------------------------------------------------------------


class ViolationFilters(BaseModel):
    category: str | None = None
    rule: str | None = None
    severity: str | None = None
    verified: Literal["yes", "no"] | None = None
    confirmed: Literal["yes", "no", "unset"] | None = None  # unset: made before core v3
    needs_review: bool = False
    channel: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    all_scopes: bool = False  # also signals of analyses the core marked out_of_scope


class ViolationRow(BaseModel):
    id: int
    analysis_id: int
    item_id: str
    external_ref: str | None
    channel: str | None
    posted_at: datetime | None
    analysed_at: datetime | None
    rule_id: str
    rule_title: str | None
    category: str
    severity: str
    confidence: float
    verified_evidence: bool
    source_verified: bool
    quote_head: str
    scope: str | None = None
    confirmed: bool | None = None
    needs_review: bool | None = None


class RuleStat(BaseModel):
    rule_id: str
    rule_title: str | None
    total: int
    unverified: int
    confirmed: int = 0

    @property
    def unverified_share(self) -> float:
        return self.unverified / self.total if self.total else 0.0


class ViolationPage(BaseModel):
    core: CoreInfo
    filters: ViolationFilters
    rows: list[ViolationRow]
    total: int
    page: int
    per_page: int
    pages: int
    stats: list[RuleStat]


# --- runs and errors ------------------------------------------------------------------------


class FetchRunOut(BaseModel):
    id: int
    cycle_id: str
    username: str | None
    mode: str
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    duration_sec: float | None
    pages_fetched: int
    new_count: int
    edited_count: int
    unchanged_count: int
    media_stored: int
    errors: list


class ChannelErrorOut(BaseModel):
    username: str | None
    at: datetime | None
    run_id: int | None
    status: str
    message: str


class VideoOut(BaseModel):
    media_id: int
    item_id: str
    external_ref: str
    status: str
    reason: str | None
    attempts: int | None
    downloadable: bool | None
    size_bytes: int | None
    duration_sec: int | None
    checked_at: str | None
    page_url: str | None


class CoreErrorOut(BaseModel):
    item_id: str
    external_ref: str | None
    channel: str | None
    analysis_status: str
    attempts: int | None
    last_error: str | None
    next_attempt_at: datetime | None
    claimed_at: datetime | None


class AnalysisErrorOut(BaseModel):
    id: int
    item_id: str
    trigger: str
    finished_at: datetime | None
    error: str | None


class RunsOut(BaseModel):
    core: CoreInfo
    cycles: list[CycleInfo]
    runs: list[FetchRunOut]
    channel_errors: list[ChannelErrorOut]
    videos: list[VideoOut]
    video_counts: dict[str, int]
    core_errors: list[CoreErrorOut]
    processing: list[CoreErrorOut]
    analysis_errors: list[AnalysisErrorOut]


# --- costs ----------------------------------------------------------------------------------


class CostRow(BaseModel):
    key: str
    calls: int
    cache_hits: int
    tokens_in: int
    tokens_out: int
    cost_usd: float


class CostRunOut(BaseModel):
    """One analysis run of the core (core.db `costs` table, migration 0002)."""

    id: int
    trigger: str
    started_at: datetime | None
    finished_at: datetime | None
    items: int
    api_calls: int
    tokens_in: int
    tokens_out: int
    cached_tokens: int
    cost_usd: float
    by_stage: dict
    by_model: dict
    note: str | None


class CostsOut(BaseModel):
    core: CoreInfo
    runs: list[CostRunOut] = Field(default_factory=list)
    total_usd: float = 0.0
    today_usd: float = 0.0
    calls: int = 0
    by_day: list[CostRow] = Field(default_factory=list)
    by_model: list[CostRow] = Field(default_factory=list)
    by_stage: list[CostRow] = Field(default_factory=list)
    by_trigger: list[CostRow] = Field(default_factory=list)
    analyses: int = 0  # current analyses (latest done per item)
    ads: int = 0
    avg_per_analysis_usd: float | None = None
    avg_per_ad_analysis_usd: float | None = None
    cost_per_found_ad_usd: float | None = None


# --- knowledge ------------------------------------------------------------------------------


class SourceOut(BaseModel):
    ref: str
    file: str
    document: str | None = None
    article: str | None = None
    title: str | None = None
    url: str | None = None
    edition_checked_at: str | None = None
    fetched_at: str | None = None
    text: str = ""
    verified: bool = False
    verified_at: str | None = None
    verified_by: str | None = None
    is_todo: bool = False
    text_sha256_ok: bool | None = None  # None: no hash recorded
    edition_notes: list[str] = Field(default_factory=list)
    used_by: list[str] = Field(default_factory=list)  # rule ids (source_refs and fine_ref)
    error: str | None = None

    @property
    def label(self) -> str:
        return source_label(self.ref, self.article, self.title)


def source_label(ref: str, article: str | None, title: str | None) -> str:
    doc = ref.split("/", 1)[0]
    art = article or ref.rsplit("/", 1)[-1]
    num = art if not art.isdigit() else f"{art}-modda"
    return f"{doc} · {num}" + (f" ({title})" if title else "")


class RuleOut(BaseModel):
    id: str
    file: str
    category: str | None
    category_title: str | None
    title: str
    question: str
    severity: str
    severity_by_gate: dict[str, str]
    signals: list[str]
    strong_signals: list[str]
    features: list[str]
    always_check_in: list[str]
    source_refs: list[SourceRefOut]
    fine_ref: SourceRefOut | None
    uses_registry: bool
    enabled: bool
    signal_count: int | None = None  # violation signals in current analyses


class PrecedentOut(BaseModel):
    """A company or page the committee already fined (knowledge/precedents/)."""

    name: str
    kind: str | None
    platform: str | None
    category: str | None
    decision_date: str | None
    source_url: str | None
    verified: bool
    active: bool
    note: str | None


class KnowledgeOut(BaseModel):
    core: CoreInfo
    version: str | None
    rules: list[RuleOut]
    sources: list[SourceOut]
    problems: list[str]
    file_errors: list[str]
    analyses_by_version: dict[str, int] = Field(default_factory=dict)
    precedents: list[PrecedentOut] = Field(default_factory=list)


# --- actions --------------------------------------------------------------------------------


class ActionOut(BaseModel):
    ok: bool
    action: str
    message: str
    data: dict = Field(default_factory=dict)


# --- core v3: evidence, funnel, registries, eval, digests -----------------------------------


class EvidenceListOut(BaseModel):
    core: CoreInfo
    available: bool
    rows: list[EvidenceOut] = Field(default_factory=list)


class FunnelEdgeOut(BaseModel):
    src_username: str
    kind: str
    count: int
    first_seen: datetime | None
    last_seen: datetime | None
    evidence: list[str] = Field(default_factory=list)  # post URLs (untrusted: shown through safe_url)


class FunnelNodeOut(BaseModel):
    ref: str
    title: str | None
    node_type: str
    probe_status: str | None
    counter: int | None
    counter_kind: str | None
    scope: str | None
    score: float  # sum(edge count x source risk), as `python -m yadro suggest-channels`
    edges: int
    sources: list[str]
    kinds: list[str]
    estimated: bool  # some source risk is a triage estimate (no analyses in the window yet)
    category_hint: str | None
    precedent: dict | None = None
    tracked: bool = False
    signal_posts: int | None = None  # t.me preview posts with a rule signal (core 0004)
    problem: str | None = None  # why the core does not suggest it (yadro.funnel.suggestion_problem)
    edge_list: list[FunnelEdgeOut] = Field(default_factory=list)


class FunnelOut(BaseModel):
    core: CoreInfo
    available: bool
    message: str | None = None
    nodes_total: int = 0
    window_days: int | None = None
    totals: dict[str, int] = Field(default_factory=dict)
    channels: list[FunnelNodeOut] = Field(default_factory=list)  # suggestions
    rejected: list[FunnelNodeOut] = Field(default_factory=list)  # channels the core does not suggest, with why
    unknown: list[FunnelNodeOut] = Field(default_factory=list)  # not probed yet
    contacts: list[FunnelNodeOut] = Field(default_factory=list)  # groups, users, bots: never suggested
    watched: list[FunnelNodeOut] = Field(default_factory=list)  # already watched


class RegistryOut(BaseModel):
    name: str
    title: str
    publisher: str | None
    services: list[str]
    rows: int
    meta_row_count: int | None
    statuses: dict[str, int]
    fetched_at: str | None
    as_of: str | None
    source_url: str | None
    verified: bool
    todo: str | None
    notes: list[str]
    sha256: str | None
    sha_ok: bool | None  # CSV bytes vs meta.yaml sha256; None when meta has none
    problems: list[str] = Field(default_factory=list)


class RegistriesOut(BaseModel):
    registries: list[RegistryOut]
    skipped: list[str]  # other formats (licenses.csv, risky_domains.csv)
    errors: list[str]


class RegistryRowsOut(BaseModel):
    registry: RegistryOut
    q: str | None
    rows: list[dict]
    total: int


class EvalBatchOut(BaseModel):
    name: str
    created_at: str | None
    method: str | None
    n_selected: int | None
    rules_version: str | None
    rows: int
    labelled: int
    has_report: bool
    problems: list[str] = Field(default_factory=list)


class EvalOut(BaseModel):
    batches: list[EvalBatchOut]


class DigestOut(BaseModel):
    name: str
    kind: str  # md | html
    at: datetime | None
    size_bytes: int
