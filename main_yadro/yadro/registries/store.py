"""knowledge/registries/<name>.csv + <name>.meta.yaml, and the raw downloads under
core_data/registry_cache/<name>/.

CSV columns are fixed (COLUMNS); source-specific fields go into `extra` (a JSON object). The meta file
records where the list came from and the sha256 of the CSV bytes, so a check can cite exactly which
version of the list it used. `verified` stays false until a person compares the list with the source.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path

import yaml

from yadro.registries.normalize import (collapse, domain_norm, iso_date, license_norm, name_norm, normalize_phone,
                                        region_of, stir_norm)

COLUMNS = ("name_raw", "name_norm", "stir", "license_no", "license_valid_until", "phones", "domains", "region",
           "status", "extra")
STATUSES = ("active", "expired", "terminated", "suspended", "unknown")
META_ORDER = ("name", "title", "source_url", "source_page", "fetched_at", "row_count", "sha256", "raw_sha256",
              "parser", "verified", "todo", "notes")


def _unique(values) -> list[str]:
    out: list[str] = []
    for v in values:
        if v and v not in out:
            out.append(v)
    return out


def make_row(*, name_raw: str, stir: str | None = None, license_no: str | None = None,
             license_valid_until: str | None = None, phones=(), domains=(), address: str | None = None,
             region: str | None = None, status: str = "active", extra: dict | None = None) -> dict[str, str]:
    """One CSV row with every key normalised (phones +998XXXXXXXXX, domains without www., ISO dates)."""
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    address = collapse(address) or None
    ext = {k: v for k, v in {"address": address, **(extra or {})}.items() if v not in (None, "", [], {})}
    return {
        "name_raw": collapse(name_raw),
        "name_norm": name_norm(name_raw),
        "stir": stir_norm(stir) or "",
        "license_no": license_norm(license_no),
        "license_valid_until": iso_date(license_valid_until) or "",
        "phones": ";".join(_unique(normalize_phone(p) for p in phones)),
        "domains": ";".join(_unique(domain_norm(d) for d in domains)),
        "region": region if region is not None else region_of(address),
        "status": status,
        "extra": json.dumps(ext, ensure_ascii=False, sort_keys=True),
    }


def csv_bytes(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(COLUMNS), lineterminator="\n", extrasaction="raise")
    w.writeheader()
    for row in rows:
        w.writerow({c: row.get(c, "") for c in COLUMNS})
    return buf.getvalue().encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)


def registry_paths(knowledge_dir: Path, name: str) -> tuple[Path, Path]:
    base = Path(knowledge_dir) / "registries"
    return base / f"{name}.csv", base / f"{name}.meta.yaml"


def write_registry(knowledge_dir: Path, name: str, rows: list[dict], meta: dict) -> tuple[Path, dict]:
    """Writes the CSV, then the meta file pointing at it (row_count and sha256 are computed here)."""
    data = csv_bytes(rows)
    full = {**meta, "name": name, "row_count": len(rows), "sha256": sha256_hex(data), "verified": False}
    full.setdefault("todo", None)
    ordered = {k: full.get(k) for k in META_ORDER} | {k: v for k, v in full.items() if k not in META_ORDER}
    csv_path, meta_path = registry_paths(knowledge_dir, name)
    _atomic_write(csv_path, data)
    _atomic_write(meta_path, yaml.safe_dump(ordered, allow_unicode=True, sort_keys=False, width=1000).encode())
    return csv_path, ordered


def read_meta(path: Path) -> dict:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def save_raw(cache_root: Path, name: str, downloads: list, stamp: str) -> list[dict]:
    """Every download of one fetch: <stamp>.<ext> for the first, <stamp>.<n>.<ext> for the rest, plus a
    <stamp>.manifest.json listing url -> file -> sha256. Paths are relative to core_data/."""
    folder = Path(cache_root) / name
    folder.mkdir(parents=True, exist_ok=True)
    files = []
    for n, dl in enumerate(downloads, start=1):
        fname = f"{stamp}.{dl.extension}" if n == 1 else f"{stamp}.{n}.{dl.extension}"
        (folder / fname).write_bytes(dl.content)
        files.append({"url": dl.url, "final_url": dl.final_url, "file": f"{Path(cache_root).name}/{name}/{fname}",
                      "sha256": dl.sha256, "bytes": len(dl.content), "fetched_at": dl.fetched_at})
    manifest = json.dumps(files, ensure_ascii=False, indent=1).encode()
    (folder / f"{stamp}.manifest.json").write_bytes(manifest)
    return files


def raw_digest(files: list[dict]) -> str | None:
    """sha256 of the single download, or of the "<sha256>  <url>" lines when there were several."""
    if not files:
        return None
    if len(files) == 1:
        return files[0]["sha256"]
    return sha256_hex("\n".join(f"{f['sha256']}  {f['url']}" for f in files).encode())
