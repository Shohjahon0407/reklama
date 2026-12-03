"""Demo snapshot: a self-contained, read-only copy of the data that shows the system without Telegram or
Gemini (`python -m yadro demo-snapshot`; then DATA_ROOT=<folder>, see yadro.config).

<out_root>/<YYYYMMDD-HHMMSSZ>/
  door1_data/door1.db       SQLite backup, journal_mode=DELETE, file mode 444
  door1_data/media/...      stored media of the selected items (same relative paths as in door1.db)
  door1_data/snapshots/...  page copies of the selected items (same relative paths)
  core_data/core.db         SQLite backup at this code's alembic head, journal_mode=DELETE, file mode 444
  core_data/evidence/...    newest evidence package (folder + zip) of each selected analysis
  knowledge/, eval/         copied whole
  README.md, snapshot.json  how to run it; what is inside (sources, counts, sizes, revisions, selection)

Selection, "the most important analyses": every current high, then medium, then samples of the rest taken
round-robin across categories. Only that material counts against the size cap; the databases, knowledge/
and eval/ always go in. Everything is selected from the copied databases, so the snapshot is consistent
even while the parser daemon and the core keep writing.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import shlex
import shutil
import sqlite3
from collections import Counter, deque
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from sqlalchemy import make_url

from main_yadro.readers import door1
from yadro.config import DATA_ROOT_ENV, DEMO_ROOT, Settings
from yadro.db.session import alembic_config, upgrade_db

log = logging.getLogger(__name__)

DEFAULT_TOP = 200
DEFAULT_MAX_SIZE_GB = 2.0
GB = 1024 ** 3
MB = 1024 ** 2
STAMP_FORMAT = "%Y%m%d-%H%M%SZ"
SNAPSHOT_FORMAT = 1
RISK_BANDS = ("high", "medium")
REST_ORDER = {"low": 0, "none": 1}  # after the bands: low before none before not scored
NO_CATEGORY = "-"
OUT_OF_SCOPE = "out_of_scope"
MATERIAL_KINDS = ("media", "page", "evidence")
README_PICKS = 10
PANEL_URL = "http://127.0.0.1:8080"
_CHUNK = 1024 * 1024


class DemoError(RuntimeError):
    """The snapshot could not be made; nothing is left in the output folder."""


@dataclass(frozen=True)
class Candidate:
    analysis_id: int
    item_id: str
    risk_level: str | None
    categories: tuple[str, ...] = ()
    scope: str | None = None

    @property
    def out_of_scope(self) -> bool:
        return self.scope == OUT_OF_SCOPE


@dataclass(frozen=True)
class Pick:
    candidate: Candidate
    reason: str  # high, medium or category:<CODE>


# --- selection --------------------------------------------------------------------------------


def select_analyses(candidates: list[Candidate], top: int) -> list[Pick]:
    """The `top` most important analyses: every high, then medium (in-scope sources first, newest first
    within each), then the rest round-robin across categories."""
    picks: list[Pick] = []
    for level in RISK_BANDS:
        band = sorted((c for c in candidates if c.risk_level == level),
                      key=lambda c: (c.out_of_scope, -c.analysis_id))
        picks.extend(Pick(c, level) for c in band)
    picks = picks[:max(top, 0)]
    rest = [c for c in candidates if c.risk_level not in RISK_BANDS]
    return picks + _round_robin(rest, top - len(picks))


def _round_robin(candidates: list[Candidate], n: int) -> list[Pick]:
    """One analysis per category in turn (codes in alphabetical order, uncategorised last); within a
    category low before none, in-scope before out_of_scope, newest first. Each analysis is taken once."""
    if n <= 0:
        return []
    buckets: dict[str, deque[Candidate]] = {}
    for c in sorted(candidates, key=lambda c: (REST_ORDER.get(c.risk_level or "", len(REST_ORDER)),
                                               c.out_of_scope, -c.analysis_id)):
        for code in c.categories or (NO_CATEGORY,):
            buckets.setdefault(code, deque()).append(c)
    order = sorted(buckets, key=lambda code: (code == NO_CATEGORY, code))
    taken: set[int] = set()
    out: list[Pick] = []
    while len(out) < n:
        took = False
        for code in order:
            queue = buckets[code]
            while queue and queue[0].analysis_id in taken:
                queue.popleft()
            if not queue:
                continue
            c = queue.popleft()
            taken.add(c.analysis_id)
            out.append(Pick(c, f"category:{code}"))
            took = True
            if len(out) == n:
                break
        if not took:
            break
    return out


def load_candidates(core_db: Path, gate: str = door1.GATE) -> list[Candidate]:
    """Current analyses (core.db view current_analyses) of one gate."""
    with closing(_ro(core_db)) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type = 'view' AND name = 'current_analyses'").fetchone():
            raise DemoError(f"{core_db}: no current_analyses view (core.db revision {_alembic_version(con)}); "
                            "run any core command once so it migrates")
        cols = {r[1] for r in con.execute("PRAGMA table_info(current_analyses)")}
        scope = "scope" if "scope" in cols else "NULL"
        rows = con.execute(f"SELECT id, item_id, risk_level, categories, {scope} FROM current_analyses "
                           "WHERE gate = ? ORDER BY id", (gate,)).fetchall()
    return [Candidate(r[0], r[1], r[2], _codes(r[3]), r[4]) for r in rows]


def _codes(value) -> tuple[str, ...]:
    try:
        codes = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return ()
    if not isinstance(codes, list):
        return ()
    return tuple(dict.fromkeys(str(c) for c in codes if c))


def evidence_rows(core_db: Path, analysis_ids: list[int]) -> dict[int, dict]:
    """analysis id -> its newest evidence_index row (none before core migration 0003)."""
    wanted = set(analysis_ids)
    out: dict[int, dict] = {}
    with closing(_ro(core_db)) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'evidence_index'").fetchone():
            return {}
        for aid, row_id, path, zip_path, zip_sha256 in con.execute(
                "SELECT analysis_id, id, path, zip_path, zip_sha256 FROM evidence_index ORDER BY id"):
            if aid in wanted:
                out[aid] = {"evidence_id": row_id, "path": path, "zip_path": zip_path, "zip_sha256": zip_sha256}
    return out


# --- databases --------------------------------------------------------------------------------


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)


def _alembic_version(con: sqlite3.Connection) -> str | None:
    try:
        row = con.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def core_head() -> tuple[str | None, set[str]]:
    """(this code's core.db alembic head, every revision it knows)."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    return script.get_current_head(), {r.revision for r in script.walk_revisions()}


def upgrade_core_copy(path: Path) -> str | None:
    """Brings a core.db copy made by older code up to this code's head: DATA_ROOT never migrates, and the
    models would not match an older schema. Returns the revision the copy had, None when nothing changed
    (already at head, or a revision this code does not know, which is left as it is)."""
    with closing(sqlite3.connect(path)) as con:
        before = _alembic_version(con)
    head, known = core_head()
    if before == head or before not in known:
        return None
    upgrade_db(f"sqlite:///{path}")
    log.info("demo snapshot: core.db copy migrated %s -> %s", before, head)
    return before


def _backup(src: Path, dst: Path) -> None:
    """Consistent copy through the backup API: one step under one read transaction, so it is safe while
    another process writes the source in WAL mode. The source is opened mode=ro and never changed."""
    if not src.is_file():
        raise DemoError(f"database not found: {src}")
    with closing(_ro(src)) as source, closing(sqlite3.connect(dst)) as target:
        source.backup(target)


def _seal(dst: Path) -> dict:
    """Makes the copy one self-contained file (journal_mode=DELETE needs no -wal/-shm next to it, so it
    opens read-only from any medium) and checks it."""
    with closing(sqlite3.connect(dst)) as con:
        # The backup carries the source header, i.e. WAL mode; switching back rewrites it.
        mode = str(con.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
        check = [str(r[0]) for r in con.execute("PRAGMA integrity_check")]
        version = _alembic_version(con)
    if mode != "delete":
        raise DemoError(f"{dst}: journal_mode is {mode!r} after the copy, expected 'delete'")
    if check != ["ok"]:
        raise DemoError(f"{dst}: integrity_check failed: {'; '.join(check[:5])}")
    leftovers = [p.name for p in (dst.with_name(f"{dst.name}-wal"), dst.with_name(f"{dst.name}-shm")) if p.exists()]
    if leftovers:
        raise DemoError(f"{dst}: {', '.join(leftovers)} left next to the copy")
    return {"bytes": dst.stat().st_size, "sha256": _sha256(dst), "journal_mode": mode, "integrity_check": "ok",
            "alembic": version}


def copy_database(src: Path, dst: Path, upgrade_core: bool = False) -> dict:
    """Copies a live SQLite database into `dst` (backup API), optionally migrates a core.db copy to head,
    and seals it (journal_mode=DELETE, integrity_check ok)."""
    _backup(src, dst)
    upgraded_from = upgrade_core_copy(dst) if upgrade_core else None
    return {"source": str(src), **_seal(dst), "upgraded_from": upgraded_from}


def _sqlite_file(url: str, name: str) -> Path:
    u = make_url(url)
    db = u.database or ""
    if u.get_backend_name() != "sqlite" or not db or db == ":memory:":
        raise DemoError(f"{name} is not a SQLite file ({u.render_as_string(hide_password=True)}); "
                        "demo-snapshot copies SQLite databases only")
    if db.startswith("file:"):
        db = db[len("file:"):].split("?", 1)[0]
    return Path(db).expanduser().resolve()


def core_db_source(settings: Settings) -> Path:
    if settings.core_db_url:
        return _sqlite_file(settings.core_db_url, "core.db")
    return (settings.core_data_dir / "core.db").resolve()


def door_source(settings: Settings) -> tuple[Path, Path]:
    """(door1_data/ root that media and page paths are relative to, door1.db file)."""
    root, url = door1._url(**settings.door_kwargs(door1.GATE))
    return root, _sqlite_file(url, "door1.db")


# --- files ------------------------------------------------------------------------------------


def _sha256(path: Path, gz: bool = False) -> str:
    h = hashlib.sha256()
    with (gzip.open(path, "rb") if gz else path.open("rb")) as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _copy(src: Path, dst: Path) -> str:
    """Copies the bytes and returns their sha256 (one pass)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    with src.open("rb") as fin, dst.open("wb") as fout:
        while chunk := fin.read(_CHUNK):
            h.update(chunk)
            fout.write(chunk)
    return h.hexdigest()


def _safe_rel(value: str | None) -> PurePosixPath | None:
    """A stored relative path; None when it is empty, absolute or climbs out with '..'."""
    if not value or "\x00" in value:
        return None
    p = PurePosixPath(value.replace("\\", "/"))
    if p.is_absolute() or not p.parts or ".." in p.parts:
        return None
    return p


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()] if root.is_dir() else []


def _tree_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in _files(root))


@dataclass
class Material:
    """Files copied into the snapshot under one size cap, each destination once. A file whose hash
    disagrees with its database row is reported and left out, never copied."""

    limit: int
    used: int = 0
    files: Counter = field(default_factory=Counter)
    sizes: Counter = field(default_factory=Counter)
    skipped: list[dict] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)
    _done: dict[Path, bool] = field(default_factory=dict)

    def _fits(self, kind: str, size: int, entry: dict) -> bool:
        if self.used + size <= self.limit:
            return True
        self.skipped.append({"kind": kind, **entry, "bytes": size})
        log.debug("size cap: %s %s (%d bytes) left out", kind, entry.get("path"), size)
        return False

    def _problem(self, kind: str, entry: dict, reason: str) -> bool:
        self.problems.append({"kind": kind, **entry, "problem": reason})
        log.warning("demo snapshot: %s %s left out: %s", kind, entry.get("path"), reason)
        return False

    def _add(self, kind: str, size: int) -> None:
        self.used += size
        self.files[kind] += 1
        self.sizes[kind] += size

    def file(self, kind: str, src_root: Path, dst_root: Path, rel: str | None, sha256: str | None, ref: dict,
             gz: bool = False) -> bool:
        """gz: `sha256` is of the uncompressed content (door page copies)."""
        entry = {"path": rel, **ref}
        rel_path = _safe_rel(rel)
        if rel_path is None:
            return self._problem(kind, entry, "path is not relative to the data folder")
        dst = dst_root / rel_path
        if dst in self._done:
            return self._done[dst]
        self._done[dst] = False
        src = src_root / rel_path
        if not src.is_file():
            return self._problem(kind, entry, "file missing")
        size = src.stat().st_size
        if not self._fits(kind, size, entry):
            return False
        digest = _copy(src, dst)
        if gz and sha256:
            try:
                digest = _sha256(dst, gz=True)
            except (OSError, EOFError) as e:
                digest = f"unreadable: {e}"
        if sha256 and digest != sha256:
            dst.unlink()
            return self._problem(kind, entry, f"sha256 {digest} does not match the database ({sha256})")
        self._add(kind, size)
        self._done[dst] = True
        return True

    def package(self, src_root: Path, dst_root: Path, row: dict, ref: dict) -> bool:
        """An evidence package: its folder and its zip (the zip hash is the integrity anchor)."""
        entry = {"path": row["path"], "zip_path": row["zip_path"], **ref}
        folder_rel, zip_rel = _safe_rel(row["path"]), _safe_rel(row["zip_path"])
        if folder_rel is None or zip_rel is None:
            return self._problem("evidence", entry, "path is not relative to core_data/")
        folder, zip_file = src_root / folder_rel, src_root / zip_rel
        if not folder.is_dir() or not zip_file.is_file():
            return self._problem("evidence", entry, "package folder or zip missing")
        size = _tree_bytes(folder) + zip_file.stat().st_size
        if not self._fits("evidence", size, entry):
            return False
        zip_dst = dst_root / zip_rel
        digest = _copy(zip_file, zip_dst)
        if digest != row["zip_sha256"]:
            zip_dst.unlink()
            return self._problem("evidence", entry, f"zip sha256 {digest} does not match evidence_index "
                                                    f"({row['zip_sha256']})")
        shutil.copytree(folder, dst_root / folder_rel, dirs_exist_ok=True)
        self._add("evidence", size)
        return True


# --- the snapshot -----------------------------------------------------------------------------


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _risk_counts(candidates: list[Candidate]) -> dict[str, int]:
    """risk level -> current analyses, most severe first ('-': not scored)."""
    counts = Counter(c.risk_level or "-" for c in candidates)
    order = [*RISK_BANDS, *REST_ORDER, "-"]
    return {k: counts[k] for k in sorted(counts, key=lambda k: (order.index(k) if k in order else len(order), k))}


def _check_out_root(out_root: Path, sources: dict[str, Path]) -> None:
    for name, path in sources.items():
        if out_root == path or out_root.is_relative_to(path):
            raise DemoError(f"--out {out_root} is inside {name} ({path}); choose a folder outside the live data")


def make_snapshot(settings: Settings, out_root: str | os.PathLike = DEMO_ROOT, top: int = DEFAULT_TOP,
                  max_size_gb: float = DEFAULT_MAX_SIZE_GB, now: datetime | None = None) -> dict:
    """Writes <out_root>/<YYYYMMDD-HHMMSSZ>/ and returns its summary (also saved as snapshot.json).

    The folder is built as <stamp>.partial and renamed when complete, so an interrupted run never
    leaves something that looks like a finished snapshot."""
    if settings.read_only:
        raise DemoError(f"{DATA_ROOT_ENV} points at a snapshot already; make demo snapshots from the live data")
    if top < 0:
        raise ValueError("top must be >= 0")
    if not max_size_gb > 0:
        raise ValueError("max_size_gb must be > 0")
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    out_root = Path(out_root).expanduser().resolve()
    door_root, door_db = door_source(settings)
    core_db = core_db_source(settings)
    knowledge = settings.knowledge_dir.resolve()
    eval_dir = settings.eval_dir.resolve()
    if not knowledge.is_dir():
        raise DemoError(f"knowledge folder not found: {knowledge}")
    _check_out_root(out_root, {"door1_data": door_root, "core_data": settings.core_data_dir.resolve(),
                               "knowledge": knowledge, "eval": eval_dir})
    stamp = now.strftime(STAMP_FORMAT)
    final = out_root / stamp
    if final.exists():
        raise DemoError(f"{final} already exists")
    partial = out_root / f"{stamp}.partial"
    out_root.mkdir(parents=True, exist_ok=True)
    try:
        partial.mkdir()
    except FileExistsError:
        raise DemoError(f"{partial} exists: another demo-snapshot is running, or remove it") from None
    try:
        summary = _build(settings, partial, final, door_root, door_db, core_db, knowledge, eval_dir,
                         top, max_size_gb, now)
        partial.rename(final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    log.info("demo snapshot written: %s (%d analyses, %.1f MB)", final, summary["counts"]["analyses"],
             summary["sizes"]["total"] / MB)
    return summary


def _build(settings: Settings, work: Path, final: Path, door_root: Path, door_db: Path, core_db: Path,
           knowledge: Path, eval_dir: Path, top: int, max_size_gb: float, now: datetime) -> dict:
    door_dst, core_dst = work / "door1_data", work / "core_data"
    door_dst.mkdir()
    core_dst.mkdir()
    door_copy, core_copy = door_dst / "door1.db", core_dst / "core.db"
    # core.db first: an item is in door1.db before the core can analyse it, so every analysis in the core
    # copy then has its item in the door copy taken right after.
    databases = {"core": copy_database(core_db, core_copy, upgrade_core=True)}
    databases["door1"] = copy_database(door_db, door_copy)
    ignore = shutil.ignore_patterns("__pycache__", ".*.tmp")
    shutil.copytree(knowledge, work / "knowledge", ignore=ignore)
    # Read-only files: a tool pointed at the snapshot (e.g. the panel's "verify source") fails instead of
    # silently editing the copy of the knowledge base.
    for f in (work / "knowledge").rglob("*"):
        if f.is_file():
            f.chmod(0o444)
    has_eval = eval_dir.is_dir()
    if has_eval:
        shutil.copytree(eval_dir, work / "eval", ignore=ignore)
    (work / ".gitignore").write_text("*\n", encoding="utf-8")  # door data must never reach git
    fixed = {"door1_db": databases["door1"]["bytes"], "core_db": databases["core"]["bytes"],
             "knowledge": _tree_bytes(work / "knowledge"), "eval": _tree_bytes(work / "eval")}

    # Everything below reads the copies: the selection and the files match the copied databases exactly.
    door_kw = {"data_dir": door_dst, "database_url": f"sqlite:///{door_copy}"}
    candidates = load_candidates(core_copy)
    picks = select_analyses(candidates, top)
    packages = evidence_rows(core_copy, [p.candidate.analysis_id for p in picks])
    records = door1.item_records([p.candidate.item_id for p in picks], **door_kw)
    material = Material(limit=int(max_size_gb * GB), used=sum(fixed.values()))
    zips: list[str] = []
    for p in picks:
        c = p.candidate
        ref = {"item_id": c.item_id, "analysis_id": c.analysis_id}
        for snap in door1.item_snapshots(c.item_id, **door_kw):
            if snap["page_path"]:
                material.file("page", door_root, door_dst, snap["page_path"], snap["page_sha256"], ref, gz=True)
        for m in door1.item_media(c.item_id, **door_kw):
            if m["status"] == "stored" and m["local_path"]:
                material.file("media", door_root, door_dst, m["local_path"], m["sha256"], ref)
        row = packages.get(c.analysis_id)
        if row and material.package(settings.core_data_dir, core_dst, row, ref):
            zips.append(row["zip_path"])
    if material.skipped:
        log.warning("size cap %.2f GB: %d file(s), %.1f MB left out (listed in snapshot.json)", max_size_gb,
                    len(material.skipped), sum(s["bytes"] for s in material.skipped) / MB)

    statuses = door1.status_counts(**door_kw)
    summary = {
        "format": SNAPSHOT_FORMAT,
        "created_at": _utc_iso(now),
        "path": str(final),
        "limits": {"top": top, "max_size_gb": max_size_gb},
        "sources": {"door1_db": str(door_db), "door1_data": str(door_root), "core_db": str(core_db),
                    "core_data": str(settings.core_data_dir.resolve()), "knowledge": str(knowledge),
                    "eval": str(eval_dir) if has_eval else None},
        "alembic": {"door1": databases["door1"]["alembic"], "core": databases["core"]["alembic"]},
        "databases": {
            "door1": {**databases["door1"], "sources": len(door1.list_sources(**door_kw)),
                      "items": sum(statuses.values()), "items_by_status": statuses},
            "core": {**databases["core"], "current_analyses": len(candidates),
                     "risk_levels": _risk_counts(candidates)},
        },
        "counts": {
            "analyses": len(picks),
            "items": len({p.candidate.item_id for p in picks}),
            "by_reason": {"high": sum(p.reason == "high" for p in picks),
                          "medium": sum(p.reason == "medium" for p in picks),
                          "category_samples": sum(p.reason.startswith("category:") for p in picks)},
            "samples_by_category": dict(Counter(p.reason.split(":", 1)[1] for p in picks
                                                if p.reason.startswith("category:"))),
            "media_files": material.files["media"],
            "page_copies": material.files["page"],
            "evidence_packages": material.files["evidence"],
            "knowledge_files": len(_files(work / "knowledge")),
            "eval_files": len(_files(work / "eval")),
        },
        "sizes": {**fixed, "media": material.sizes["media"], "pages": material.sizes["page"],
                  "evidence": material.sizes["evidence"], "total": material.used},
        "analysis_ids": [p.candidate.analysis_id for p in picks],
        "selected": [{"analysis_id": p.candidate.analysis_id, "item_id": p.candidate.item_id,
                      "risk_level": p.candidate.risk_level, "categories": list(p.candidate.categories),
                      "scope": p.candidate.scope, "reason": p.reason,
                      "url": (records.get(p.candidate.item_id) or {}).get("url")} for p in picks],
        "evidence_zips": zips,
        "skipped": {
            "size_cap": {"files": len(material.skipped), "bytes": sum(s["bytes"] for s in material.skipped),
                         "by_kind": {k: sum(s["kind"] == k for s in material.skipped) for k in MATERIAL_KINDS},
                         "list": material.skipped},
            "problems": material.problems,
        },
    }
    (work / "snapshot.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (work / "README.md").write_text(render_readme(summary), encoding="utf-8")
    for db in (door_copy, core_copy):
        db.chmod(0o444)
    return summary


# --- README -----------------------------------------------------------------------------------


def _mb(n: int) -> str:
    return f"{n / MB:.1f} MB"


def render_readme(s: dict) -> str:
    path = s["path"]
    q = shlex.quote  # paths go into shell commands below; a folder may have spaces in its name
    c, z, db = s["counts"], s["sizes"], s["databases"]
    risks = db["core"]["risk_levels"]
    by_reason = c["by_reason"]
    cap = s["skipped"]["size_cap"]
    samples = ", ".join(f"{k} {v}" for k, v in sorted(c["samples_by_category"].items())) or "-"
    core_rev = s["alembic"]["core"] or "-"
    if db["core"].get("upgraded_from"):
        core_rev += f" (manbada {db['core']['upgraded_from']}; nusxa shu kodning migratsiyasiga ko'tarilgan)"
    zip_example = q(f"{path}/core_data/{s['evidence_zips'][0]}") if s.get("evidence_zips") else "<zip>"
    lines = [
        f"# Demo nusxa — {s['created_at'].replace('T', ' ').replace('Z', ' UTC')}",
        "",
        "Reklama muvofiqligi tizimining internetsiz ishlaydigan nusxasi (`python -m yadro demo-snapshot`).",
        "Telegram ham, Gemini ham kerak emas: yadro va panel faqat shu papkani, faqat o'qish rejimida o'qiydi.",
        "Kod bu yerda yo'q — `solid_add` loyihasi va uning `.venv` muhiti o'rnatilgan bo'lishi kerak.",
        "",
        f"Papka: `{path}`",
        "",
        "## Ichida",
        "",
        "| Yo'l | Mazmuni |",
        "|---|---|",
        f"| `door1_data/door1.db` | 1-eshik (Telegram) bazasi: {db['door1']['sources']} ta kanal, "
        f"{db['door1']['items']} ta post; alembic `{s['alembic']['door1'] or '-'}`, {_mb(z['door1_db'])} |",
        f"| `door1_data/media/` | tanlangan postlarning rasm va videolari: {c['media_files']} ta fayl, "
        f"{_mb(z['media'])} |",
        f"| `door1_data/snapshots/` | shu postlar olingan sahifalarning to'liq nusxasi (dalil): "
        f"{c['page_copies']} ta, {_mb(z['pages'])} |",
        f"| `core_data/core.db` | yadro bazasi: {db['core']['current_analyses']} ta joriy tahlil (high "
        f"{risks.get('high', 0)}, medium {risks.get('medium', 0)}, low {risks.get('low', 0)}, none "
        f"{risks.get('none', 0)}); alembic `{core_rev}`, {_mb(z['core_db'])} |",
        f"| `core_data/evidence/` | dalil paketlari (papka + zip): {c['evidence_packages']} ta, {_mb(z['evidence'])} |",
        f"| `knowledge/` | qoidalar, qonun moddalari, reyestrlar, pretsedentlar: {c['knowledge_files']} ta fayl |",
    ]
    if c["eval_files"]:
        lines.append(f"| `eval/` | baholash yorliqlari: {c['eval_files']} ta fayl |")
    lines += [
        "| `snapshot.json` | to'liq tavsif: manba yo'llari, sonlar, hajmlar, sha256, tanlangan tahlillar, "
        "tashlab ketilganlar |",
        "",
        f"Jami hajm: {_mb(z['total'])} (chegara `--max-size-gb {s['limits']['max_size_gb']:g}`).",
        "",
        "Ikkala baza SQLite backup API bilan nusxalangan (parser va yadro ishlab turgan paytda ham izchil),",
        "`journal_mode=DELETE` ga o'tkazilgan (`-wal`/`-shm` fayllarsiz, faqat o'qiladigan diskdan ham ochiladi),",
        "`PRAGMA integrity_check` natijasi `ok`; fayllar faqat o'qish uchun (444).",
        "",
        "## Tanlov",
        "",
        f"Eng muhim {c['analyses']} ta tahlil (`--top {s['limits']['top']}`): avval barcha `high` "
        f"({by_reason['high']}), keyin `medium` ({by_reason['medium']}), keyin qolganlaridan har toifadan navbat "
        f"bilan ({by_reason['category_samples']}: {samples}).",
        "Media, sahifa nusxalari va dalil paketlari faqat shu tahlillar uchun ko'chirilgan; boshqa postlar va",
        "tahlillar bazalarda bor, lekin ularning fayllari bu nusxada yo'q.",
    ]
    if cap["files"]:
        kinds = ", ".join(f"{k} {n}" for k, n in cap["by_kind"].items() if n)
        lines.append(f"Hajm chegarasi tufayli {cap['files']} ta fayl ({_mb(cap['bytes'])}) ko'chirilmadi ({kinds}); "
                     "ro'yxati `snapshot.json` → `skipped.size_cap` da.")
    else:
        lines.append("Hajm chegarasi tufayli hech narsa tashlab ketilmadi.")
    if s["skipped"]["problems"]:
        lines.append(f"{len(s['skipped']['problems'])} ta fayl topilmadi yoki hashi bazadagiga mos kelmadi — "
                     "`snapshot.json` → `skipped.problems`.")
    picks = s["selected"][:README_PICKS]
    if picks:
        lines += ["", f"Ko'rsatish uchun (birinchi {len(picks)} ta):", "",
                  "| # | Xavf | Toifalar | Post | Panelda |", "|---|---|---|---|---|"]
        for n, p in enumerate(picks, 1):
            lines.append(f"| {n} | {p['risk_level'] or '-'} | {', '.join(p['categories']) or '-'} | "
                         f"{p['url'] or p['item_id']} | {PANEL_URL}/items/{p['item_id']} |")
    lines += [
        "",
        "## Yadro (tarmoqsiz, faqat o'qish)",
        "",
        "`solid_add/.venv` faollashtirilgan holda (istalgan papkadan):",
        "",
        "```bash",
        f"DATA_ROOT={q(path)} python -m yadro stats",
        f"DATA_ROOT={q(path)} python -m yadro stats --costs",
        f"DATA_ROOT={q(path)} python -m yadro suggest-channels",
        f"DATA_ROOT={q(path)} python -m yadro digest --since 7d",
        f"DATA_ROOT={q(path)} python -m yadro registry list",
        f"DATA_ROOT={q(path)} python -m yadro evidence verify {zip_example}",
        "```",
        "",
        "- `stats` — statuslar, xavf darajalari, toifalar, buzilishlar, triage; `stats --costs` — kunlik va oylik",
        "  xarajat (ro'yxat narxida).",
        "- `suggest-channels` — kuzatuvga nomzod kanallar va kontaktlar xaritasi (saqlangan probe natijalari bilan).",
        "- `digest --since 7d` — oxirgi 7 kun bo'yicha xulosa.",
        "- `registry list` — reyestrlar (`knowledge/registries/`).",
        "- `evidence verify` — dalil paketining (zip) butunligini tekshirish"
        + ("." if s.get("evidence_zips") else "; bu nusxada dalil paketi yo'q."),
        "",
        "`DATA_ROOT` rejimida yadro bu papkaga hech narsa yozmaydi: migratsiya yo'q, `core.db` `mode=ro` bilan",
        "ochiladi, log fayli yozilmaydi; yuqoridagi buyruqlar tarmoqqa chiqmaydi. Yozadigan yoki tarmoqqa chiqadigan",
        "buyruqlar (`run-once`, `daemon`, `analyze`, `scope`, `funnel`, `probe`, `suggest-channels --probe`,",
        "`demo-snapshot` ...) 2-kod bilan rad etiladi.",
        "",
        "## Panel",
        "",
        "Panel `DATA_ROOT` rejimida faqat o'qiydi: barcha harakatlar o'chirilgan (403), `actions.log` yozilmaydi,",
        "bazalar `mode=ro&immutable=1` bilan ochiladi, sarlavhada \"DEMO (<sana>)\" ko'rinadi, tarmoq kerak emas.",
        "`solid_add/.venv` faollashtirilgan holda (istalgan papkadan):",
        "",
        "```bash",
        f"DATA_ROOT={q(path)} python -m panel                     # {PANEL_URL}",
        "```",
        "",
        "## Boshqa kompyuterda",
        "",
        "Papkani butunligicha ko'chiring (masalan, fleshkaga) va buyruqlarda `DATA_ROOT` (panel uchun `PANEL_*`)",
        "ga yangi absolyut yo'lni yozing. U yerda `solid_add` loyihasi va `.venv` o'rnatilgan bo'lishi kerak;",
        "internet kerak emas. Bazalar butunligini `snapshot.json` dagi `sha256` qiymatlari bilan tekshirish mumkin.",
        "",
    ]
    return "\n".join(lines)
