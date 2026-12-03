from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Stores naive UTC, returns aware UTC (SQLite has no time zones)."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime given; all times must be timezone-aware UTC")
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        return None if value is None else value.replace(tzinfo=timezone.utc)


class Base(DeclarativeBase):
    pass


class EvalRun(Base):
    __tablename__ = "eval_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    labels_sha256: Mapped[str | None] = mapped_column(String(64))
    split: Mapped[str | None] = mapped_column(String(16))
    n_items: Mapped[int] = mapped_column(Integer, default=0)
    rules_version: Mapped[str | None] = mapped_column(String(32))
    pipeline_version: Mapped[str | None] = mapped_column(String(32))
    models: Mapped[dict] = mapped_column(JSON, default=dict)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    report_path: Mapped[str | None] = mapped_column(Text)


class Analysis(Base):
    __tablename__ = "analyses"
    __table_args__ = (
        Index("ix_analyses_item", "gate", "item_id", "id"),
        Index("ix_analyses_status", "status"),
        Index("ix_analyses_rules_version", "rules_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[str] = mapped_column(String(64))
    gate: Mapped[str] = mapped_column(String(32))
    evidence_snapshot_id: Mapped[str | None] = mapped_column(String(32))
    # queue (normal flow), manual (`analyze`), dry (`run-once --dry-run`), eval
    trigger: Mapped[str] = mapped_column(String(16), default="queue")
    eval_run_id: Mapped[int | None] = mapped_column(ForeignKey("eval_runs.id"))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # running, done, error, superseded (the door recorded an edit while this was running)
    status: Mapped[str] = mapped_column(String(16), default="running")
    is_ad: Mapped[bool | None] = mapped_column(Boolean)
    ad_confidence: Mapped[float | None] = mapped_column(Float)
    categories: Mapped[list] = mapped_column(JSON, default=list)
    advertiser_guess: Mapped[str | None] = mapped_column(Text)
    risk_level: Mapped[str | None] = mapped_column(String(8))  # high, medium, low, none
    risk_score: Mapped[float | None] = mapped_column(Float)
    summary_uz: Mapped[str | None] = mapped_column(Text)
    combined_text: Mapped[str | None] = mapped_column(Text)
    language_stats: Mapped[dict] = mapped_column(JSON, default=dict)
    media_not_analyzed: Mapped[bool] = mapped_column(Boolean, default=False)
    media_gaps: Mapped[list] = mapped_column(JSON, default=list)
    prefilter: Mapped[dict] = mapped_column(JSON, default=dict)
    candidate_rules: Mapped[list] = mapped_column(JSON, default=list)
    dropped_violations: Mapped[list] = mapped_column(JSON, default=list)
    stages: Mapped[dict] = mapped_column(JSON, default=dict)
    rules_version: Mapped[str | None] = mapped_column(String(32))
    pipeline_version: Mapped[str | None] = mapped_column(String(32))
    models: Mapped[dict] = mapped_column(JSON, default=dict)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    # v2 columns are all nullable: other readers (the admin panel) insert rows with fixed column lists.
    triage_tier: Mapped[str | None] = mapped_column(String(8))  # skip, cheap, full
    triage_score: Mapped[int | None] = mapped_column(Integer)
    triage_reasons: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    triage_control: Mapped[bool | None] = mapped_column(Boolean)  # a skip sent through the full pipeline
    scope: Mapped[str | None] = mapped_column(String(16))  # uz, out_of_scope, unknown
    precedent_hits: Mapped[list | None] = mapped_column(JSON(none_as_null=True))  # NULL when nothing matched
    # v3: an inspector must look (registry no_match/ambiguous, ...); never set by a human decision.
    needs_review: Mapped[bool | None] = mapped_column(Boolean)
    review_reasons: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    advertiser: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))  # name, type, license_claimed, service

    chunks: Mapped[list[Chunk]] = relationship(back_populates="analysis", cascade="all, delete-orphan",
                                               order_by="Chunk.ord")
    violations: Mapped[list[Violation]] = relationship(back_populates="analysis", cascade="all, delete-orphan",
                                                       order_by="Violation.id")
    registry_checks: Mapped[list[RegistryCheck]] = relationship(back_populates="analysis",
                                                                cascade="all, delete-orphan")


class Chunk(Base):
    """Exactly the material a given analysis saw; evidence quotes point into these."""

    __tablename__ = "chunks"
    __table_args__ = (UniqueConstraint("analysis_id", "source_id", name="uq_chunks_analysis_source"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id", ondelete="CASCADE"))
    ord: Mapped[int] = mapped_column(Integer)
    source_id: Mapped[str] = mapped_column(String(128))  # post_text, image:<sha>, video_frame:<sha>#2 ...
    kind: Mapped[str] = mapped_column(String(32))
    media_sha256: Mapped[str | None] = mapped_column(String(64))
    frame_index: Mapped[int | None] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text, default="")
    text_latin: Mapped[str | None] = mapped_column(Text)
    visual_description: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(16))
    extraction_id: Mapped[int | None] = mapped_column(ForeignKey("extractions.id"))

    analysis: Mapped[Analysis] = relationship(back_populates="chunks")


class Extraction(Base):
    """Cache of media -> text work, keyed by file hash so the same file is never paid for twice."""

    __tablename__ = "extractions"
    __table_args__ = (
        UniqueConstraint("media_sha256", "kind", "frame_index", "extractor_version", name="uq_extractions_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    media_sha256: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))  # image_ocr, video_transcript, video_frame
    # -1 instead of NULL: SQLite treats NULLs as distinct, which would defeat the unique key.
    frame_index: Mapped[int] = mapped_column(Integer, default=-1)
    extractor_version: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="ok")  # ok, error, skipped
    text: Mapped[str] = mapped_column(Text, default="")
    visual_description: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(16))
    provider: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(64))
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Violation(Base):
    __tablename__ = "violations"
    __table_args__ = (Index("ix_violations_analysis", "analysis_id"), Index("ix_violations_rule", "rule_id"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id", ondelete="CASCADE"))
    rule_id: Mapped[str] = mapped_column(String(64))
    category: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(8))  # effective (after per-gate override)
    severity_base: Mapped[str | None] = mapped_column(String(8))
    evidence_quote: Mapped[str] = mapped_column(Text)
    evidence_source: Mapped[str | None] = mapped_column(String(128))  # as the model said
    matched_source: Mapped[str | None] = mapped_column(String(128))  # where verify found it
    verified_evidence: Mapped[bool] = mapped_column(Boolean, default=False)
    match_score: Mapped[float | None] = mapped_column(Float)
    match_method: Mapped[str | None] = mapped_column(String(16))  # exact, fuzzy, visual, none
    match_start: Mapped[int | None] = mapped_column(Integer)
    match_end: Mapped[int | None] = mapped_column(Integer)
    matched_text: Mapped[str | None] = mapped_column(Text)
    explanation: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    source_refs: Mapped[list] = mapped_column(JSON, default=list)
    source_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    fine_ref: Mapped[str | None] = mapped_column(String(128))
    registry_check_ids: Mapped[list] = mapped_column(JSON, default=list)
    # v3: confirmed = the quote was verified and nothing is left for a person to settle (a registry
    # "no_match" or "ambiguous" never confirms: it sets needs_review). Human decisions live in reviews.
    needs_review: Mapped[bool | None] = mapped_column(Boolean)
    confirmed: Mapped[bool | None] = mapped_column(Boolean)

    analysis: Mapped[Analysis] = relationship(back_populates="violations")


class RegistryCheck(Base):
    __tablename__ = "registry_checks"
    __table_args__ = (Index("ix_registry_checks_analysis", "analysis_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id", ondelete="CASCADE"))
    entity_type: Mapped[str] = mapped_column(String(32))
    entity_value: Mapped[str] = mapped_column(Text)
    # Column "registry" (spec name); the attribute can't be called that on a declarative class.
    registry_name: Mapped[str] = mapped_column("registry", String(32))
    matched: Mapped[bool] = mapped_column(Boolean)
    match_method: Mapped[str | None] = mapped_column(String(16))
    score: Mapped[float | None] = mapped_column(Float)
    match_details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # v3 (all nullable: rows written before 0003 have none of these)
    result: Mapped[str | None] = mapped_column(String(16))  # match, no_match, ambiguous, not_applicable, expired
    key_type: Mapped[str | None] = mapped_column(String(16))  # stir, license_no, domain, phone, name
    confidence: Mapped[float | None] = mapped_column(Float)  # 0..1
    needs_review: Mapped[bool | None] = mapped_column(Boolean)
    service: Mapped[str | None] = mapped_column(String(16))  # umra, bank, mfo, lombard, payment, developer, crypto ...
    matched_row: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))  # the registry row, as stored
    registry_fetched_at: Mapped[str | None] = mapped_column(String(32))
    registry_sha256: Mapped[str | None] = mapped_column(String(64))

    analysis: Mapped[Analysis] = relationship(back_populates="registry_checks")


class EvidenceIndex(Base):
    """One evidence package (folder + zip) per analysis build; the zip hash is the integrity anchor."""

    __tablename__ = "evidence_index"
    __table_args__ = (Index("ix_evidence_index_analysis", "analysis_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id", ondelete="CASCADE"))
    gate: Mapped[str] = mapped_column(String(32))
    item_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    path: Mapped[str] = mapped_column(Text)  # folder, relative to core_data/
    zip_path: Mapped[str] = mapped_column(Text)  # relative to core_data/
    zip_sha256: Mapped[str] = mapped_column(String(64))
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    files: Mapped[int] = mapped_column(Integer, default=0)
    risk_level: Mapped[str | None] = mapped_column(String(8))
    post_deleted: Mapped[bool | None] = mapped_column(Boolean)


class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (
        CheckConstraint("decision IN ('confirmed', 'rejected', 'needs_expert')", name="ck_reviews_decision"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    violation_id: Mapped[int] = mapped_column(ForeignKey("violations.id", ondelete="CASCADE"))
    reviewer: Mapped[str] = mapped_column(String(128))
    decision: Mapped[str] = mapped_column(String(16))
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class QueueState(Base):
    """Attempt counters and claims; door databases only hold the status itself."""

    __tablename__ = "queue_state"
    __table_args__ = (PrimaryKeyConstraint("gate", "item_id", name="pk_queue_state"),)

    gate: Mapped[str] = mapped_column(String(32))
    item_id: Mapped[str] = mapped_column(String(64))
    snapshot_id: Mapped[str | None] = mapped_column(String(32))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    next_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_analysis_id: Mapped[int | None] = mapped_column(Integer)
    # Set by `reprocess --channel`: a person put the item back, so the channel tier policy must not skip it.
    policy_override: Mapped[bool | None] = mapped_column(Boolean)


class ApiCall(Base):
    """Every paid call (LLM, STT) with its cost; rows with status ok double as a response cache."""

    __tablename__ = "api_calls"
    __table_args__ = (
        Index("ix_api_calls_request_hash", "request_hash"),
        Index("ix_api_calls_analysis", "analysis_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int | None] = mapped_column(ForeignKey("analyses.id", ondelete="SET NULL"))
    stage: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    from_cache: Mapped[bool] = mapped_column(Boolean, default=False)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    thinking_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    audio_seconds: Mapped[float | None] = mapped_column(Float)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    # ok, error, invalid (schema), blocked (safety), max_tokens
    status: Mapped[str] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(Text)
    response_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class SourceScope(Base):
    """Jurisdiction of a source: is its audience Uzbekistan (uz), clearly elsewhere, or unknown."""

    __tablename__ = "source_scope"
    __table_args__ = (PrimaryKeyConstraint("gate", "username", name="pk_source_scope"),)

    gate: Mapped[str] = mapped_column(String(32))
    username: Mapped[str] = mapped_column(String(64))
    scope: Mapped[str] = mapped_column(String(16))
    uz_score: Mapped[float | None] = mapped_column(Float)
    foreign_score: Mapped[float | None] = mapped_column(Float)
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    posts_considered: Mapped[int] = mapped_column(Integer, default=0)
    computed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class FunnelEdge(Base):
    """A link from a tracked source to another Telegram name (or to another tracked source)."""

    __tablename__ = "funnel_edges"
    __table_args__ = (
        UniqueConstraint("src_source_id", "dst_ref", "kind", name="uq_funnel_edges"),
        Index("ix_funnel_edges_dst", "dst_ref"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    src_source_id: Mapped[int] = mapped_column(Integer)
    src_username: Mapped[str] = mapped_column(String(64))
    dst_ref: Mapped[str] = mapped_column(String(128))  # lowercase username
    # forward, mention, tg_link, button, shared_affiliate, shared_promo, shared_phone
    kind: Mapped[str] = mapped_column(String(24))
    count: Mapped[int] = mapped_column(Integer, default=0)
    first_seen: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_seen: Mapped[datetime | None] = mapped_column(UTCDateTime)
    evidence: Mapped[list] = mapped_column(JSON, default=list)  # a few post URLs / shared values


class FunnelNode(Base):
    __tablename__ = "funnel_nodes"

    ref: Mapped[str] = mapped_column(String(128), primary_key=True)  # lowercase username
    display_name: Mapped[str | None] = mapped_column(String(128))  # as written by Telegram
    node_type: Mapped[str] = mapped_column(String(16), default="unknown")  # channel, group, user, bot, unknown
    probe_status: Mapped[str | None] = mapped_column(String(24))  # ok, preview_disabled, not_found, error
    title: Mapped[str | None] = mapped_column(Text)
    counter: Mapped[int | None] = mapped_column(Integer)
    counter_kind: Mapped[str | None] = mapped_column(String(24))  # subscribers, members
    description: Mapped[str | None] = mapped_column(Text)
    scope: Mapped[str | None] = mapped_column(String(16))
    probed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    tracked: Mapped[bool] = mapped_column(Boolean, default=False)
    signal_posts: Mapped[int | None] = mapped_column(Integer)  # t.me/s/ preview posts with a rule regex hit


class Cost(Base):
    """One row per analysis run: what it cost."""

    __tablename__ = "costs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trigger: Mapped[str] = mapped_column(String(16))  # run-once, daemon, dry, eval, manual
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    items: Mapped[int] = mapped_column(Integer, default=0)
    api_calls: Mapped[int] = mapped_column(Integer, default=0)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    by_stage: Mapped[dict] = mapped_column(JSON, default=dict)
    by_model: Mapped[dict] = mapped_column(JSON, default=dict)
    note: Mapped[str | None] = mapped_column(Text)


CURRENT_ANALYSES_VIEW = """
CREATE VIEW current_analyses AS
SELECT a.* FROM analyses a
JOIN (
    SELECT gate, item_id, MAX(id) AS id FROM analyses
    WHERE status = 'done' AND "trigger" NOT IN ('eval', 'dry')
    GROUP BY gate, item_id
) latest ON latest.id = a.id
"""
