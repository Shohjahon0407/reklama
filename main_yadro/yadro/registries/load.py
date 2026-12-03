"""Loading knowledge/registries/*.csv (with their .meta.yaml) for matching; cached per file version.

Two layouts are read: the current one (store.COLUMNS) and the older hand-filled one (licenses.csv
"company_name,stir,license_type,..." and developers.csv "company_name,stir,registry_no,..."), whose
rows are mapped onto the same Row shape. risky_domains.csv is not a licence registry.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from yadro.extract.text import canon_text
from yadro.registries.normalize import domain_norm, iso_date, license_norm, name_norm, normalize_phone, stir_norm
from yadro.registries.store import read_meta

NOT_REGISTRIES = {"risky_domains.csv"}
# Which service a registry answers for (the matcher's SERVICE_REGISTRIES is the other direction).
REGISTRY_SERVICES = {
    "umra_operators": ("umra",), "banks": ("bank",), "microfinance": ("mfo",), "pawnshops": ("lombard",),
    "payment_orgs": ("payment",), "e_money_systems": ("payment",), "payment_system_operators": ("payment",),
    "developers": ("developer",), "crypto_providers": ("crypto",),
}
INACTIVE = {"expired", "terminated", "suspended"}
_LEGACY_TYPES = (
    ("mfo", r"mikromoliya|mikrokredit|mikroqarz|\bmfo\b|microfinance|microcredit"),
    ("lombard", r"lombard|pawn"),
    ("payment", r"tolov|payment"),
    ("bank", r"\bbank"),
    ("umra", r"umra|hajj?\b"),
    ("crypto", r"kripto|crypto"),
    ("developer", r"quruvchi|developer|qurilish|ulush"),
)


@dataclass
class Row:
    name_raw: str
    name_norm: str
    stir: str = ""
    license_no: str = ""
    license_valid_until: str = ""
    phones: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    region: str = ""
    status: str = "unknown"
    extra: dict = field(default_factory=dict)
    services: tuple[str, ...] = ()  # legacy rows: the services their licence type covers
    variants: tuple[str, ...] = ()  # name_norm plus normalised aliases (brands, short names)
    branch_phones: tuple[str, ...] = ()

    @property
    def entity(self) -> str:
        """Rows of one organisation (several licences, old and new) share this key."""
        return self.stir or self.name_norm

    def active_on(self, day: date) -> bool:
        if self.status in INACTIVE:
            return False
        return not self.license_valid_until or self.license_valid_until >= day.isoformat()

    def stored(self) -> dict:
        """The row as written in the CSV (what registry_checks.matched_row keeps)."""
        return {"name_raw": self.name_raw, "name_norm": self.name_norm, "stir": self.stir,
                "license_no": self.license_no, "license_valid_until": self.license_valid_until,
                "phones": ";".join(self.phones), "domains": ";".join(self.domains), "region": self.region,
                "status": self.status, "extra": self.extra}


@dataclass
class Registry:
    name: str
    path: Path
    rows: list[Row]
    meta: dict
    legacy: bool = False
    services: tuple[str, ...] = ()

    @property
    def title(self) -> str:
        return self.meta.get("title") or self.name

    @property
    def todo(self) -> str | None:
        return self.meta.get("todo") or None

    @property
    def fetched_at(self) -> str | None:
        v = self.meta.get("fetched_at")
        return str(v) if v else None

    @property
    def sha256(self) -> str | None:
        return self.meta.get("sha256")

    @property
    def source_url(self) -> str:
        return self.meta.get("source_url") or ""

    @property
    def publisher(self) -> str:
        return self.meta.get("publisher") or urlsplit(self.source_url).hostname or "-"

    def rows_for(self, service: str) -> list[Row]:
        if not self.legacy:
            return self.rows
        return [r for r in self.rows if service in r.services]

    def usable_for(self, service: str) -> bool:
        return not self.todo and bool(self.rows_for(service))


_CACHE: dict[Path, tuple[tuple, dict[str, Registry]]] = {}


def load_registries(knowledge_dir: Path) -> dict[str, Registry]:
    base = (Path(knowledge_dir) / "registries").resolve()
    files = sorted(p for p in base.glob("*.csv") if p.name not in NOT_REGISTRIES) if base.exists() else []
    sig = tuple((p.name, *_stamp(p), *_stamp(p.with_suffix(".meta.yaml"))) for p in files)
    cached = _CACHE.get(base)
    if cached and cached[0] == sig:
        return cached[1]
    regs = {p.stem: _load(p) for p in files}
    _CACHE[base] = (sig, regs)
    return regs


def _stamp(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
    except FileNotFoundError:
        return (0, -1)
    return (st.st_mtime_ns, st.st_size)


def _load(path: Path) -> Registry:
    data = path.read_bytes()
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        raw = list(reader)
    meta = read_meta(path.with_suffix(".meta.yaml"))
    if "company_name" in header:
        rows = [r for r in (_legacy_row(x, path.stem) for x in raw) if r is not None]
        meta = {"title": path.stem, "source_url": next((x.get("source_url") for x in raw if x.get("source_url")), ""),
                "sha256": hashlib.sha256(data).hexdigest(), "verified": False, "legacy": True, **meta}
        services = tuple(sorted({s for r in rows for s in r.services}))
        return Registry(path.stem, path, rows, meta, legacy=True, services=services)
    rows = [_row(x) for x in raw if (x.get("name_raw") or "").strip()]
    services = tuple(meta.get("services") or REGISTRY_SERVICES.get(path.stem, ()))
    return Registry(path.stem, path, rows, meta, services=services)


def _split(value: str | None) -> tuple[str, ...]:
    return tuple(v for v in (value or "").split(";") if v)


def _row(x: dict) -> Row:
    try:
        extra = json.loads(x.get("extra") or "{}")
    except json.JSONDecodeError:
        extra = {}
    if not isinstance(extra, dict):
        extra = {}
    norm = x.get("name_norm") or name_norm(x.get("name_raw"))
    aliases = [name_norm(a) for a in extra.get("aliases") or [] if isinstance(a, str)]
    branch = []
    for b in extra.get("branches") or []:
        for p in (b.get("phones") if isinstance(b, dict) else None) or []:
            if p not in branch:
                branch.append(p)
    return Row(name_raw=x.get("name_raw") or "", name_norm=norm, stir=x.get("stir") or "",
               license_no=x.get("license_no") or "", license_valid_until=x.get("license_valid_until") or "",
               phones=_split(x.get("phones")), domains=_split(x.get("domains")), region=x.get("region") or "",
               status=x.get("status") or "unknown", extra=extra,
               variants=tuple(dict.fromkeys(v for v in [norm, *aliases] if v)), branch_phones=tuple(branch))


def _legacy_row(x: dict, registry: str) -> Row | None:
    name = (x.get("company_name") or "").strip()
    if not name:
        return None
    aliases = [a.strip() for a in (x.get("aliases") or "").split("|") if a.strip()]
    domains = tuple(d for d in (domain_norm(a) for a in aliases) if d)
    names = [a for a in aliases if domain_norm(a) is None and not a.startswith("@")]
    kind = x.get("license_type") or ("developer" if registry == "developers" else "")
    services = tuple(s for s, rx in _LEGACY_TYPES if re.search(rx, canon_text(kind)))
    norm = name_norm(name)
    phones = tuple(p for p in (normalize_phone(a) for a in aliases) if p)
    extra = {k: v for k, v in {"license_type": x.get("license_type"), "projects": x.get("projects"),
                               "source_url": x.get("source_url"), "aliases": names}.items() if v}
    return Row(name_raw=name, name_norm=norm, stir=stir_norm(x.get("stir")) or "",
               license_no=license_norm(x.get("license_no") or x.get("registry_no")),
               license_valid_until=iso_date(x.get("valid_until")) or "", phones=phones, domains=domains,
               region=x.get("region") or "", status="unknown", extra=extra, services=services,
               variants=tuple(dict.fromkeys(v for v in [norm, *(name_norm(a) for a in names)] if v)))
