"""Read-only access to door1.db, with core.db attached as schema "core".

Both files are written concurrently by the parser daemon and the core (SQLite WAL). The panel opens
them only with mode=ro and query_only, runs every statement in autocommit (no transaction held
between statements) and closes the connection when the request ends, so it never takes a write lock
and never keeps the WAL from being checkpointed.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from panel.schemas import CoreInfo

BUSY_TIMEOUT_MS = 5000
CORE_REVISIONS = ("0001", "0002", "0003", "0004")  # migrations this panel knows; newer ones still work if additive

# Every core column the panel reads. A missing one means the core schema moved on and the SQL in
# panel/data/core.py has to follow; until then core sections say so instead of failing.
CORE_REQUIRED: dict[str, set[str]] = {
    "analyses": {
        "id", "item_id", "gate", "evidence_snapshot_id", "trigger", "started_at", "finished_at", "status",
        "is_ad", "ad_confidence", "categories", "advertiser_guess", "risk_level", "risk_score", "summary_uz",
        "combined_text", "language_stats", "media_not_analyzed", "media_gaps", "prefilter", "candidate_rules",
        "dropped_violations", "stages", "rules_version", "pipeline_version", "models", "cost_usd", "tokens_in",
        "tokens_out", "cache_read_tokens", "duration_ms", "error",
    },
    "chunks": {"id", "analysis_id", "ord", "source_id", "kind", "media_sha256", "frame_index", "text",
               "visual_description", "language"},
    "violations": {
        "id", "analysis_id", "rule_id", "category", "severity", "severity_base", "evidence_quote",
        "evidence_source", "matched_source", "verified_evidence", "match_score", "match_method", "match_start",
        "match_end", "matched_text", "explanation", "confidence", "source_refs", "source_verified", "fine_ref",
        "registry_check_ids",
    },
    "registry_checks": {"id", "analysis_id", "entity_type", "entity_value", "registry", "matched", "match_method",
                        "score", "match_details"},
    "queue_state": {"gate", "item_id", "snapshot_id", "attempts", "last_error", "claimed_at", "next_attempt_at",
                    "last_analysis_id"},
    "api_calls": {"id", "analysis_id", "stage", "provider", "model", "from_cache", "tokens_in", "tokens_out",
                  "thinking_tokens", "cached_tokens", "cost_usd", "duration_ms", "status", "error", "created_at"},
}
# Added by core migrations 0002 and 0003. Read when present; an older core.db (e.g. an old sandbox)
# simply lacks them.
CORE_OPTIONAL_COLUMNS = {
    "analyses": ("triage_tier", "triage_score", "triage_reasons", "triage_control", "scope", "precedent_hits",
                 "needs_review", "review_reasons", "advertiser"),
    "violations": ("needs_review", "confirmed"),
    "registry_checks": ("result", "key_type", "confidence", "needs_review", "service", "matched_row",
                        "registry_fetched_at", "registry_sha256"),
}
CORE_OPTIONAL_TABLES = ("source_scope", "costs", "evidence_index", "funnel_nodes", "funnel_edges")
# door1 migration 0002 (python -m parser check-deleted).
DOOR_OPTIONAL_COLUMNS = {
    "items": ("deleted_at", "deleted_checked_at"),
    "sources": ("tier", "avatar_path"),
    "scan_cycles": ("id",),
}
OUT_OF_SCOPE = "out_of_scope"

# The core's current analysis of an item: the latest finished one that came from the real queue
# (same rule as core.db's current_analyses view; eval and dry runs never count).
CURRENT_ANALYSES_CTE = """cur AS (
    SELECT MAX(id) AS id FROM core.analyses
    WHERE status = 'done' AND "trigger" NOT IN ('eval', 'dry')
    GROUP BY gate, item_id
)"""


def current_analysis_id_sql(item_alias: str = "i") -> str:
    return (f"(SELECT MAX(x.id) FROM core.analyses x WHERE x.gate = {item_alias}.gate "
            f"AND x.item_id = {item_alias}.id AND x.status = 'done' AND x.\"trigger\" NOT IN ('eval', 'dry'))")


class DataUnavailable(Exception):
    """door1.db is missing or cannot be read."""


class CoreUnavailable(Exception):
    """core.db is missing or its schema is not what the panel expects."""


def ro_uri(path: Path, immutable: bool = False) -> str:
    # immutable=1: a frozen demo snapshot (files 0444, maybe on a read-only disk): no locks, no journal.
    return path.resolve().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")


def _fold(value):
    return value.casefold() if isinstance(value, str) else value


def connect(path: Path, immutable: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(ro_uri(path, immutable), uri=True, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    con.create_function("pfold", 1, _fold, deterministic=True)
    return con


def jload(value, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


@dataclass
class CoreState:
    available: bool
    message: str | None = None
    warning: str | None = None
    revision: str | None = None
    columns: dict[str, set[str]] | None = None  # optional columns found, per table
    tables: set[str] | None = None  # optional tables found

    def info(self) -> CoreInfo:
        return CoreInfo(available=self.available, message=self.message, warning=self.warning, revision=self.revision)

    def has_column(self, table: str, column: str) -> bool:
        return self.available and column in (self.columns or {}).get(table, set())

    def has_table(self, table: str) -> bool:
        return self.available and table in (self.tables or set())

    def scope_filter(self, alias: str = "a", include_out_of_scope: bool = False) -> str:
        """SQL condition that leaves out analyses the core marked out_of_scope (reports do by default)."""
        if include_out_of_scope or not self.has_column("analyses", "scope"):
            return "1 = 1"
        return f"{alias}.scope IS NOT '{OUT_OF_SCOPE}'"


class Reader:
    """One read-only view of door1.db (+ core.db when usable) for the length of a request."""

    def __init__(self, door1_db: Path, core_db: Path, immutable: bool = False):
        self.door1_db = door1_db
        self.core_db = core_db
        self.immutable = immutable
        self.con: sqlite3.Connection | None = None
        self.core = CoreState(False, "Yadro hali natija yozmagan")
        self.door_columns: dict[str, set[str]] = {}

    def __enter__(self) -> Reader:
        if not self.door1_db.exists():
            raise DataUnavailable(f"door1.db topilmadi: {self.door1_db}")
        try:
            self.con = connect(self.door1_db, self.immutable)
            self.con.execute("SELECT 1 FROM items LIMIT 1")
            for table, optional in DOOR_OPTIONAL_COLUMNS.items():
                have = {r[1] for r in self.con.execute(f"PRAGMA main.table_info({table})")}
                self.door_columns[table] = {c for c in optional if c in have}
        except sqlite3.Error as e:
            self.close()
            raise DataUnavailable(f"door1.db o'qilmadi: {e}") from e
        self.core = self._attach_core()
        self.con.execute("PRAGMA query_only=1")
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def core_columns(self, table: str) -> set[str]:
        if not self.core.available:
            return set()
        return {r[1] for r in self.con.execute(f"PRAGMA core.table_info({table})")}

    def door_has(self, table: str, column: str) -> bool:
        return column in self.door_columns.get(table, set())

    @classmethod
    def for_settings(cls, settings) -> Reader:
        return cls(settings.door1_db, settings.core_db, immutable=settings.read_only)

    def close(self) -> None:
        if self.con is not None:
            self.con.close()
            self.con = None

    def _attach_core(self) -> CoreState:
        if not self.core_db.exists():
            return CoreState(False, "Yadro hali natija yozmagan (core.db yo'q)")
        try:
            self.con.execute("ATTACH DATABASE ? AS core", (ro_uri(self.core_db, self.immutable),))
        except sqlite3.Error as e:
            return CoreState(False, f"core.db ochilmadi: {e}")
        problems = []
        try:
            for table, cols in CORE_REQUIRED.items():
                have = {r[1] for r in self.con.execute(f"PRAGMA core.table_info({table})")}
                if not have:
                    problems.append(f"{table} jadvali yo'q")
                elif cols - have:
                    problems.append(f"{table}: {', '.join(sorted(cols - have))} yo'q")
        except sqlite3.Error as e:
            problems.append(str(e))
        if problems:
            self._detach()
            if all(p.endswith("jadvali yo'q") for p in problems) and len(problems) == len(CORE_REQUIRED):
                return CoreState(False, "Yadro hali natija yozmagan (core.db bo'sh)")
            return CoreState(False, "Yadro bazasi sxemasi kutilganidan farq qiladi: " + "; ".join(problems))
        warning = None
        try:
            rev = self.con.execute("SELECT version_num FROM core.alembic_version").fetchone()
        except sqlite3.Error:
            rev = None
        revision = rev[0] if rev else None
        if revision not in CORE_REVISIONS:
            warning = (f"core.db migratsiyasi {revision or 'noma’lum'}, panel {', '.join(CORE_REVISIONS)} "
                       "uchun yozilgan: yangi ma'lumotlar ko'rinmasligi mumkin")
        columns = {}
        for table, optional in CORE_OPTIONAL_COLUMNS.items():
            have = {r[1] for r in self.con.execute(f"PRAGMA core.table_info({table})")}
            columns[table] = {c for c in optional if c in have}
        tables = {r[0] for r in self.con.execute(
            "SELECT name FROM core.sqlite_master WHERE type = 'table'")} & set(CORE_OPTIONAL_TABLES)
        return CoreState(True, None, warning, revision, columns, tables)

    def _detach(self) -> None:
        try:
            self.con.execute("DETACH DATABASE core")
        except sqlite3.Error:
            pass

    # --- query helpers ------------------------------------------------------------------------

    def rows(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        return self.con.execute(sql, params).fetchall()

    def row(self, sql: str, params: Any = ()) -> sqlite3.Row | None:
        return self.con.execute(sql, params).fetchone()

    def value(self, sql: str, params: Any = (), default=None):
        r = self.con.execute(sql, params).fetchone()
        return default if r is None or r[0] is None else r[0]

    def require_core(self) -> None:
        if not self.core.available:
            raise CoreUnavailable(self.core.message or "core.db mavjud emas")


def in_clause(values: list, prefix: str = "p") -> tuple[str, dict]:
    params = {f"{prefix}{n}": v for n, v in enumerate(values)}
    return ", ".join(f":{k}" for k in params) or "NULL", params
