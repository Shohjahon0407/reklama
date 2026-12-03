"""Read-only views of files the core writes next to its database: registries, eval batches, digests.

Each file is read on its own, so one broken file is reported instead of taking a page down.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import yaml

from panel.schemas import DigestOut, EvalBatchOut, RegistriesOut, RegistryOut

# Other formats in knowledge/registries/ (the core's NOT_REGISTRIES plus the legacy licence list).
OTHER_FORMATS = {"risky_domains.csv", "licenses.csv"}
REGISTRY_COLUMNS = ("name_raw", "name_norm", "stir", "license_no", "license_valid_until", "phones", "domains",
                    "region", "status", "extra")
SEARCH_COLUMNS = ("name_raw", "name_norm", "stir", "license_no", "phones", "domains", "region")
REGISTRY_NAME = re.compile(r"^[a-z0-9_]{1,64}$")
BATCH_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DIGEST_NAME = re.compile(r"^digest_(\d{8}-\d{4})\.(md|html)$")
REPORT_NAME = re.compile(r"^channel_report_(\d{8}-\d{4})\.(md)$")  # core_data/reports/
MAX_TEXT_BYTES = 4 * 1024 * 1024
READ_ERRORS = (OSError, UnicodeDecodeError, csv.Error, yaml.YAMLError, ValueError)


def _plain_file(folder: Path, name: str) -> Path | None:
    """folder/name when it is a regular file inside folder (no symlink, no hidden name)."""
    if not name or name.startswith(".") or "/" in name or "\\" in name or "\x00" in name:
        return None
    path = folder / name
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if not path.resolve().is_relative_to(folder.resolve()):
            return None
    except OSError:
        return None
    return path


# --- registries -----------------------------------------------------------------------------


def _meta(path: Path) -> dict:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("meta.yaml is not a mapping")
    return data


def _text(value) -> str | None:
    return None if value is None or value == "" else str(value)


def _load(path: Path) -> tuple[RegistryOut, list[dict]] | None:
    """(summary, rows), or None when the CSV is not in the registry format."""
    data = path.read_bytes()
    reader = csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""))
    header = reader.fieldnames or []
    if "name_raw" not in header:
        return None
    rows = [{k: (v or "") for k, v in r.items() if k in REGISTRY_COLUMNS}
            for r in reader if (r.get("name_raw") or "").strip()]
    problems = []
    try:
        meta = _meta(path.with_suffix(".meta.yaml"))
    except READ_ERRORS as e:
        meta, problems = {}, [f"meta.yaml o'qilmadi: {e}"]
    if not meta and not problems:
        problems.append("meta.yaml yo'q")
    recorded = _text(meta.get("sha256"))
    sha_ok = None if not recorded else hashlib.sha256(data).hexdigest() == recorded
    if sha_ok is False:
        problems.append("CSV meta.yaml dagi sha256 ga mos emas (fayl qo'lda o'zgartirilganmi?)")
    count = meta.get("row_count")
    count = count if isinstance(count, int) else None
    if count is not None and count != len(rows):
        problems.append(f"meta.yaml da {count} qator, faylda {len(rows)}")
    statuses: dict[str, int] = {}
    for r in rows:
        key = r.get("status") or "unknown"
        statuses[key] = statuses.get(key, 0) + 1
    notes = meta.get("notes")
    services = meta.get("services")
    summary = RegistryOut(
        name=path.stem, title=_text(meta.get("title")) or path.stem, publisher=_text(meta.get("publisher")),
        services=[str(s) for s in services] if isinstance(services, list) else [], rows=len(rows),
        meta_row_count=count, statuses=statuses, fetched_at=_text(meta.get("fetched_at")),
        as_of=_text(meta.get("as_of")), source_url=_text(meta.get("source_url")),
        verified=meta.get("verified") is True, todo=_text(meta.get("todo")),
        notes=[str(n) for n in notes] if isinstance(notes, list) else ([str(notes)] if notes else []),
        sha256=recorded, sha_ok=sha_ok, problems=problems)
    return summary, rows


def registries(knowledge_dir: Path) -> RegistriesOut:
    base = knowledge_dir / "registries"
    out, skipped, errors = [], [], []
    for path in sorted(base.glob("*.csv")) if base.is_dir() else []:
        if path.name in OTHER_FORMATS or path.name.startswith("."):
            skipped.append(path.name)
            continue
        try:
            loaded = _load(path)
        except READ_ERRORS as e:
            errors.append(f"{path.name}: {e}")
            continue
        if loaded is None:
            skipped.append(path.name)
        else:
            out.append(loaded[0])
    return RegistriesOut(registries=out, skipped=skipped, errors=errors)


def registry_rows(knowledge_dir: Path, name: str, q: str | None = None) -> tuple[RegistryOut, list[dict]] | None:
    if not REGISTRY_NAME.match(name or "") or f"{name}.csv" in OTHER_FORMATS:
        return None
    path = _plain_file(knowledge_dir / "registries", f"{name}.csv")
    if path is None:
        return None
    try:
        loaded = _load(path)
    except READ_ERRORS:
        return None
    if loaded is None:
        return None
    summary, rows = loaded
    needle = (q or "").strip().casefold()
    if needle:
        rows = [r for r in rows if any(needle in (r.get(c) or "").casefold() for c in SEARCH_COLUMNS)]
    return summary, rows


# --- eval batches ---------------------------------------------------------------------------


def eval_batches(eval_dir: Path) -> list[EvalBatchOut]:
    out = []
    for folder in sorted(eval_dir.iterdir()) if eval_dir.is_dir() else []:
        if folder.name.startswith(".") or not BATCH_NAME.match(folder.name) or not folder.is_dir():
            continue
        out.append(_batch(folder))
    return out


def _batch(folder: Path) -> EvalBatchOut:
    problems, sel = [], {}
    try:
        sel = json.loads((folder / "selection.json").read_text(encoding="utf-8"))
        sel = sel if isinstance(sel, dict) else {}
    except FileNotFoundError:
        problems.append("selection.json yo'q")
    except READ_ERRORS as e:
        problems.append(f"selection.json o'qilmadi: {e}")
    rows = labelled = 0
    try:
        with (folder / "labels.csv").open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                rows += 1
                labelled += bool((r.get("gold_is_ad") or "").strip())
    except FileNotFoundError:
        problems.append("labels.csv yo'q")
    except READ_ERRORS as e:
        problems.append(f"labels.csv o'qilmadi: {e}")
    n = sel.get("n_selected")
    return EvalBatchOut(name=folder.name, created_at=_text(sel.get("created_at")), method=_text(sel.get("method")),
                        n_selected=n if isinstance(n, int) else None, rules_version=_text(sel.get("rules_version")),
                        rows=rows, labelled=labelled, has_report=_plain_file(folder, "report.md") is not None,
                        problems=problems)


def eval_batch(eval_dir: Path, name: str) -> EvalBatchOut | None:
    if not BATCH_NAME.match(name or "") or name.startswith("."):
        return None
    folder = eval_dir / name
    if folder.is_symlink() or not folder.is_dir():
        return None
    return _batch(folder)


def eval_report(eval_dir: Path, name: str) -> str | None:
    if eval_batch(eval_dir, name) is None:
        return None
    path = _plain_file(eval_dir / name, "report.md")
    if path is None:
        return None
    return path.read_bytes()[:MAX_TEXT_BYTES].decode("utf-8", errors="replace")


# --- digests --------------------------------------------------------------------------------


def digests(digests_dir: Path, pattern: re.Pattern = DIGEST_NAME) -> list[DigestOut]:
    out = []
    for path in digests_dir.iterdir() if digests_dir.is_dir() else []:
        m = pattern.match(path.name)
        if not m or _plain_file(digests_dir, path.name) is None:
            continue
        try:
            at = datetime.strptime(m.group(1), "%Y%m%d-%H%M").replace(tzinfo=timezone.utc)
        except ValueError:
            at = None
        out.append(DigestOut(name=path.name, kind=m.group(2), at=at, size_bytes=path.stat().st_size))
    out.sort(key=lambda d: (d.name[:-len(d.kind)], d.kind), reverse=True)
    return out


def digest_file(digests_dir: Path, name: str, pattern: re.Pattern = DIGEST_NAME) -> Path | None:
    if not pattern.match(name or ""):
        return None
    return _plain_file(digests_dir, name)


def reports(reports_dir: Path) -> list[DigestOut]:
    return digests(reports_dir, REPORT_NAME)


def report_text(reports_dir: Path, name: str) -> str | None:
    path = digest_file(reports_dir, name, REPORT_NAME)
    return None if path is None else path.read_bytes()[:MAX_TEXT_BYTES].decode("utf-8", errors="replace")
