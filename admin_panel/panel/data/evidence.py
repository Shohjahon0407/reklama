"""Evidence packages (core migration 0003): evidence_index rows and their zip files.

Only *.zip files inside <core_data>/evidence/ are ever served. A package folder and zip are named
after the post, so a rebuild replaces them: the newest evidence_index row of a zip_path describes
the file on disk ("current"); older rows are kept as history and are never served.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

from panel import timefmt
from panel.data.db import Reader, in_clause
from panel.data.door1 import GATE
from panel.schemas import EvidenceOut

_SELECT = """
    SELECT e.*, i.external_ref,
           e.id = (SELECT MAX(x.id) FROM core.evidence_index x WHERE x.zip_path = e.zip_path) AS is_current
    FROM core.evidence_index e LEFT JOIN items i ON i.id = e.item_id AND i.gate = e.gate
"""


def available(r: Reader) -> bool:
    return r.core.has_table("evidence_index")


def safe_zip_path(core_data_dir: Path, rel: str) -> Path | None:
    """The zip on disk for an evidence_index zip_path, or None when it is not a plain .zip file inside
    <core_data>/evidence/ (traversal, symlinks, hidden temp files such as .build-*.zip)."""
    if not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        return None
    parts = Path(rel).parts
    if not parts or any(p in ("", ".", "..") or p.startswith(".") for p in parts) or not rel.endswith(".zip"):
        return None
    root = (core_data_dir / "evidence").resolve()
    candidate = core_data_dir / rel
    try:
        if candidate.is_symlink():
            return None
        path = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


_sha_cache: dict[tuple[str, int, int], str] = {}
_sha_lock = threading.Lock()


def file_sha256(path: Path) -> str:
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _sha_lock:
        if key in _sha_cache:
            return _sha_cache[key]
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    digest = h.hexdigest()
    with _sha_lock:
        if len(_sha_cache) > 512:
            _sha_cache.clear()
        _sha_cache[key] = digest
    return digest


def _row(row, core_data_dir: Path, check: bool) -> EvidenceOut:
    current = bool(row["is_current"])
    out = EvidenceOut(
        id=row["id"], analysis_id=row["analysis_id"], item_id=row["item_id"],
        created_at=timefmt.parse_db_time(row["created_at"]), path=row["path"], zip_path=row["zip_path"],
        zip_sha256=row["zip_sha256"], manifest_sha256=row["manifest_sha256"], size_bytes=row["size_bytes"] or 0,
        files=row["files"] or 0, risk_level=row["risk_level"],
        post_deleted=None if row["post_deleted"] is None else bool(row["post_deleted"]), current=current,
        external_ref=row["external_ref"])
    if current:
        path = safe_zip_path(core_data_dir, row["zip_path"])
        if path is not None:
            out.zip_present = True
            out.zip_bytes = path.stat().st_size
            if check:
                out.sha_ok = file_sha256(path) == row["zip_sha256"]
    return out


def for_analyses(r: Reader, analysis_ids: list[int], core_data_dir: Path) -> dict[int, list[EvidenceOut]]:
    if not available(r) or not analysis_ids:
        return {}
    clause, params = in_clause(analysis_ids)
    out: dict[int, list[EvidenceOut]] = {}
    for row in r.rows(f"{_SELECT} WHERE e.analysis_id IN ({clause}) ORDER BY e.id DESC", params):
        out.setdefault(row["analysis_id"], []).append(_row(row, core_data_dir, check=True))
    return out


def listing(r: Reader, core_data_dir: Path, limit: int = 500) -> list[EvidenceOut]:
    if not available(r):
        return []
    return [_row(row, core_data_dir, check=True)
            for row in r.rows(f"{_SELECT} WHERE e.gate = ? ORDER BY e.id DESC LIMIT ?", (GATE, limit))]


def by_id(r: Reader, evidence_id: int, core_data_dir: Path) -> EvidenceOut | None:
    if not available(r):
        return None
    row = r.row(f"{_SELECT} WHERE e.id = ?", (evidence_id,))
    return None if row is None else _row(row, core_data_dir, check=False)
