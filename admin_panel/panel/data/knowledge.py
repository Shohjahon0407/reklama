"""Rules and law sources (main_yadro/knowledge/), read with the core's own models.

Files are validated one by one, so a broken file is reported next to the others instead of hiding
the whole knowledge base. The parsed view is cached until a file changes.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import ValidationError

from panel.schemas import PrecedentOut, RuleOut, SourceOut, SourceRefOut, source_label
from yadro.knowledge import RuleFile, Source, check_knowledge, is_source_file, knowledge_version, rule_files

WATCHED_DIRS = ("rules", "sources", "precedents")
DOCUMENT_LABELS = {
    "reklama_qonuni": "Reklama to‘g‘risidagi qonun",
    "davlat_tili_qonuni": "Davlat tili to‘g‘risidagi qonun",
    "pq_4732": "PQ-4732-son qaror",
}


@dataclass
class KnowledgeView:
    root: Path
    version: str | None
    rules: list[RuleOut]
    sources: dict[str, SourceOut]
    categories: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    file_errors: list[str] = field(default_factory=list)
    precedents: list[PrecedentOut] = field(default_factory=list)

    def ref(self, ref: str | None) -> SourceRefOut | None:
        if not ref:
            return None
        s = self.sources.get(ref)
        if s is None:
            return SourceRefOut(ref=ref, label=source_label(ref, None, None), url=None, verified_now=None)
        return SourceRefOut(ref=ref, label=s.label, url=s.url, verified_now=s.verified)

    def citation(self, ref: str) -> SourceRefOut | None:
        source = self.ref(ref)
        if source is None:
            return None
        record = self.sources.get(ref)
        if record is None or not record.article:
            return source
        article = f"{record.article}-modda" if record.article.isdigit() else record.article
        document = DOCUMENT_LABELS.get(ref.split("/", 1)[0], record.document)
        source.label = f"{document}, {article}" if document else article
        return source

    def rule(self, rule_id: str) -> RuleOut | None:
        return next((r for r in self.rules if r.id == rule_id), None)

    def rule_title(self, rule_id: str) -> str | None:
        r = self.rule(rule_id)
        return r.title if r else None


def source_files(root: Path) -> list[tuple[str, Path]]:
    """(ref, path) for every article file, chosen exactly as yadro.knowledge.load_sources does."""
    base = root / "sources"
    if not base.exists():
        return []
    return [(p.relative_to(base).with_suffix("").as_posix(), p)
            for p in sorted(base.rglob("*.yaml")) if is_source_file(p, base)]


def _signature(root: Path) -> tuple:
    paths = [p for sub in WATCHED_DIRS if (root / sub).exists() for p in sorted((root / sub).rglob("*.yaml"))]
    # check_knowledge also validates the registries (risky_domains.csv): its problems must not go stale.
    if (root / "registries").exists():
        paths += sorted((root / "registries").glob("*.csv"))
    sig = []
    for p in paths:
        try:
            st = p.stat()
        except OSError:  # e.g. a dangling symlink; _build reports the file itself
            sig.append((p.as_posix(), None, None))
            continue
        sig.append((p.as_posix(), st.st_mtime_ns, st.st_size))
    return tuple(sig)


_cache: dict[Path, tuple[tuple, KnowledgeView]] = {}
_lock = threading.Lock()


def load_view(root: Path) -> KnowledgeView:
    sig = _signature(root)
    with _lock:
        cached = _cache.get(root)
        if cached and cached[0] == sig:
            return cached[1]
    view = _build(root)
    with _lock:
        _cache[root] = (sig, view)
    return view


# What reading a hand-edited YAML file can raise: missing/unreadable file, broken YAML, not UTF-8 or an
# impossible date such as 2026-11-31 (ValueError), or a top level that is not a mapping.
READ_ERRORS = (OSError, ValueError, yaml.YAMLError)


def _read(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"top level must be a mapping, not {type(data).__name__}")
    return data


def _build(root: Path) -> KnowledgeView:
    file_errors: list[str] = []
    sources: dict[str, SourceOut] = {}
    for ref, path in source_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            data = _read(path)
        except READ_ERRORS as e:
            file_errors.append(f"{rel}: {e}")
            sources[ref] = SourceOut(ref=ref, file=rel, error=str(e))
            continue
        error = None
        try:
            Source(**data)
        except (ValidationError, TypeError) as e:
            error = str(e)
            file_errors.append(f"{rel}: {e}")
        text = str(data.get("text") or "")
        sha = data.get("text_sha256")
        notes = data.get("edition_notes") or []
        sources[ref] = SourceOut(
            ref=ref, file=rel, document=_str(data.get("document")), article=_str(data.get("article")),
            title=_str(data.get("title")), url=_str(data.get("url")),
            edition_checked_at=_str(data.get("edition_checked_at")), fetched_at=_str(data.get("fetched_at")),
            text=text, verified=data.get("verified") is True, verified_at=_str(data.get("verified_at")),
            verified_by=_str(data.get("verified_by")), is_todo=text.strip().upper().startswith("TODO"),
            text_sha256_ok=(hashlib.sha256(text.encode()).hexdigest() == sha) if sha else None,
            edition_notes=[str(n) for n in notes] if isinstance(notes, list) else [str(notes)], error=error,
        )

    categories: dict[str, str] = {}
    parsed: list[tuple[Path, RuleFile]] = []
    # Same file list as the core: rules/**/*.yaml, a category may be split over several files.
    for path in rule_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            rf = RuleFile(**_read(path))
        except (*READ_ERRORS, ValidationError, TypeError) as e:
            file_errors.append(f"{rel}: {e}")
            continue
        categories.setdefault(rf.category.code, rf.category.title)
        parsed.append((path, rf))

    view = KnowledgeView(root=root, version=None, rules=[], sources=sources, categories=categories,
                         file_errors=file_errors, precedents=_precedents(root, file_errors))
    for path, rf in parsed:
        for r in rf.rules:
            code = r.category or rf.category.code
            view.rules.append(RuleOut(
                id=r.id, file=path.relative_to(root).as_posix(), category=code, category_title=categories.get(code),
                title=r.title, question=r.question.strip(), severity=r.severity,
                severity_by_gate=dict(r.severity_by_gate), signals=list(r.signals),
                strong_signals=list(r.strong_signals), features=list(r.features),
                always_check_in=list(r.always_check_in), source_refs=[view.ref(x) for x in r.source_refs],
                fine_ref=view.ref(r.fine_ref), uses_registry=r.uses_registry, enabled=r.enabled,
            ))
            for ref in [*r.source_refs, *([r.fine_ref] if r.fine_ref else [])]:
                if ref in sources and r.id not in sources[ref].used_by:
                    sources[ref].used_by.append(r.id)

    try:
        view.problems = [str(p) for p in check_knowledge(root)]
    except Exception as e:  # a broken file can make the checker itself fail
        view.problems = [f"[error] check_knowledge: {e}"]
    try:
        view.version = knowledge_version(root)
    except Exception:
        view.version = None
    return view


def _str(value) -> str | None:
    return None if value is None else str(value)


def _precedents(root: Path, file_errors: list[str]) -> list[PrecedentOut]:
    """knowledge/precedents/*.yaml through the core's own loader (it is what matching uses)."""
    if not (root / "precedents").exists():
        return []
    try:
        from yadro.precedents import Precedents

        loaded = Precedents.load(root)
        # The core passes kind/platform/category/note/source_url through as raw YAML scalars.
        return [PrecedentOut(name=_str(p.name) or "", kind=_text(p.kind), platform=_text(p.platform),
                             category=_text(p.category), decision_date=_str(p.decision_date),
                             source_url=_str(p.source_url) or None, verified=bool(p.verified),
                             active=bool(p.active), note=_text(p.note)) for p in loaded.items]
    except Exception as e:  # a broken file must not take the knowledge pages down
        file_errors.append(f"precedents: {e}")
        return []


def _text(value) -> str | None:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return _str(value)


def next_unverified(view: KnowledgeView, after: str | None = None) -> str | None:
    refs = [ref for ref, s in view.sources.items() if not s.verified]
    if after in view.sources:
        order = list(view.sources)
        later = [r for r in refs if order.index(r) > order.index(after)]
        return (later or refs or [None])[0]
    return refs[0] if refs else None
