"""Loading and checking the knowledge base: law sources, rules per category, rules_version."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from rapidfuzz import fuzz

from yadro.extract.text import canon_text, has_cyrillic

Severity = Literal["high", "medium", "low", "info"]
OTHER = "OTHER"
# Deterministic features (computed by the prefilter) a rule may be triggered by.
KNOWN_FEATURES = {"foreign_currency", "no_state_language", "mixed_language", "ad_marker",
                  "ref_link", "promo_code", "income_promise", "risky_domain", "installer_file"}
SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3}
# A person confirming a source changes only these keys; they are not part of rules_version.
VERIFICATION_KEYS = ("verified", "verified_at", "verified_by")


class KnowledgeError(Exception):
    pass


class SignalTests(BaseModel):
    model_config = ConfigDict(extra="forbid")
    positive: list[str] = Field(default_factory=list)
    negative: list[str] = Field(default_factory=list)


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    category: str | None = None
    title: str
    source_refs: list[str]
    question: str
    severity: Severity
    severity_by_gate: dict[str, Severity] = Field(default_factory=dict)
    signals: list[str] = Field(default_factory=list)  # regexes over canon() text
    strong_signals: list[str] = Field(default_factory=list)  # a hit alone justifies the legal check
    features: list[str] = Field(default_factory=list)  # deterministic prefilter features
    always_check_in: list[str] = Field(default_factory=list)  # category codes or "*"
    notes_for_model: str = ""
    examples_violation: list[str] = Field(default_factory=list)
    examples_ok: list[str] = Field(default_factory=list)
    signal_tests: SignalTests = Field(default_factory=SignalTests)
    fine_ref: str | None = None
    uses_registry: bool = False
    enabled: bool = True

    def severity_for(self, gate: str) -> str:
        return self.severity_by_gate.get(gate, self.severity)


class CategoryInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str
    title: str
    description_for_model: str


class RuleFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: CategoryInfo
    rules: list[Rule]


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document: str
    article: str
    title: str | None = None
    url: str
    edition_checked_at: str | None = None
    text: str
    verified: bool = False
    verified_at: str | None = None  # UTC ISO time of the confirmation
    verified_by: str | None = None
    text_sha256: str | None = None
    html_sha256: str | None = None
    fetched_from: str | None = None
    fetched_at: str | None = None
    edition_notes: list[str] = Field(default_factory=list)  # lex.uz "(... tahririda)" notes, verbatim

    @property
    def is_todo(self) -> bool:
        return self.text.strip().upper().startswith("TODO")


@dataclass
class Knowledge:
    root: Path
    categories: dict[str, CategoryInfo]
    rules: dict[str, Rule]
    sources: dict[str, Source]
    version: str
    patterns: dict[str, list[re.Pattern]] = field(default_factory=dict)
    strong_patterns: dict[str, list[re.Pattern]] = field(default_factory=dict)
    risky_domains: dict[str, dict] = field(default_factory=dict)  # domain -> registries/risky_domains.csv row

    def active_rules(self) -> list[Rule]:
        return [r for r in self.rules.values() if r.enabled]

    def category_codes(self) -> list[str]:
        return sorted(self.categories) + [OTHER]


def is_source_file(path: Path, sources_dir: Path) -> bool:
    """An article file under knowledge/sources/ (not an index, the manifest or raw downloads)."""
    rel = path.relative_to(sources_dir)
    return not (path.name.startswith("_") or path.name == "manifest.yaml" or "_raw" in rel.parts)


def _source_fingerprint(path: Path) -> bytes:
    """Source content without the verification keys, so confirming a source by hand leaves
    rules_version unchanged (the text, the reference and everything the model sees still count)."""
    raw = path.read_bytes()
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return raw
    if not isinstance(data, dict):
        return raw
    content = {k: v for k, v in data.items() if k not in VERIFICATION_KEYS}
    return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str).encode()


def knowledge_version(root: Path) -> str:
    h = hashlib.sha256()
    for sub in ("rules", "sources"):
        base = root / sub
        if not base.exists():
            continue
        for p in sorted(base.rglob("*.yaml")):
            h.update(p.relative_to(root).as_posix().encode())
            h.update(b"\0")
            h.update(_source_fingerprint(p) if sub == "sources" and is_source_file(p, base) else p.read_bytes())
    return h.hexdigest()[:12]


def _read_yaml(path: Path):
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise KnowledgeError(f"{path}: invalid YAML: {e}") from e


def load_sources(root: Path) -> dict[str, Source]:
    sources = {}
    base = root / "sources"
    if not base.exists():
        return sources
    for p in sorted(base.rglob("*.yaml")):
        if not is_source_file(p, base):
            continue
        ref = p.relative_to(base).with_suffix("").as_posix()
        try:
            sources[ref] = Source(**(_read_yaml(p) or {}))
        except ValidationError as e:
            raise KnowledgeError(f"{p}: {e}") from e
    return sources


def source_path(root: Path, ref: str) -> Path:
    """knowledge/sources/<ref>.yaml for a source ref such as 'reklama_qonuni/modda_016'."""
    base = (root / "sources").resolve()
    path = (base / f"{ref}.yaml").resolve()
    if not path.is_relative_to(base) or not path.is_file() or not is_source_file(path, base):
        raise KnowledgeError(f"unknown source {ref!r}")
    return path


_TOP_KEY = re.compile(r"^(verified|verified_at|verified_by):")


def mark_source_verified(root: Path, ref: str, verified_by: str, now: datetime | None = None) -> Path:
    """Records that a person compared the source text with lex.uz: sets verified: true, verified_at
    and verified_by. Everything else in the file stays byte for byte as it was."""
    name = " ".join((verified_by or "").split())
    if not name or len(name) > 100 or any(ord(ch) < 32 for ch in name):
        raise KnowledgeError("verified_by must be a person's name (1-100 characters)")
    path = source_path(root, ref)
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    before = yaml.safe_load(text) or {}
    Source(**before)
    if before.get("verified") is True:
        raise KnowledgeError(f"{ref} is already verified")

    at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    lines = text.splitlines(keepends=True)
    keys = [n for n, line in enumerate(lines) if _TOP_KEY.match(line)]
    for n in keys:
        nxt = lines[n + 1] if n + 1 < len(lines) else ""
        if nxt[:1] in (" ", "\t"):  # a multi-line value cannot be replaced line by line
            raise KnowledgeError(f"{path.name}: {lines[n].split(':')[0]} spans several lines; edit it by hand")
    eol = "\r\n" if text.endswith("\r\n") or (lines and lines[0].endswith("\r\n")) else "\n"
    new_lines = [
        f"verified: true{eol}",
        yaml.safe_dump({"verified_at": at}, allow_unicode=True, width=1000).rstrip("\n") + eol,
        yaml.safe_dump({"verified_by": name}, allow_unicode=True, width=1000).rstrip("\n") + eol,
    ]
    if keys:
        # The new lines go where `verified:` (or the first verification key) was.
        rest = [line for n, line in enumerate(lines) if n > keys[0] and n not in keys]
        new_text = "".join(lines[:keys[0]] + new_lines + rest)
    else:
        new_text = text + ("" if not text or text.endswith("\n") else eol) + "".join(new_lines)

    after = yaml.safe_load(new_text) or {}
    expected = {**before, "verified": True, "verified_at": at, "verified_by": name}
    if after != expected:
        raise KnowledgeError(f"{path.name}: the edit would change more than the verification fields; "
                             "the file was left unchanged")
    Source(**after)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(new_text.encode("utf-8"))
    os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)
    return path


def load_knowledge(root: Path) -> Knowledge:
    """Loads and validates; raises KnowledgeError listing every problem that makes it unusable."""
    problems = [p for p in check_knowledge(root) if p.level == "error"]
    if problems:
        raise KnowledgeError("knowledge base has errors:\n" + "\n".join(f"  - {p}" for p in problems))
    return _load(root)


def rule_files(root: Path) -> list[Path]:
    """knowledge/rules/**/*.yaml; one category may be split over several files (e.g. rules/fraud_invest/)."""
    base = root / "rules"
    return sorted(base.rglob("*.yaml"), key=lambda p: p.relative_to(base).as_posix()) if base.exists() else []


def load_risky_domains(root: Path) -> dict[str, dict]:
    rows = {}
    for row in read_csv(root / "registries" / "risky_domains.csv"):
        domain = (row.get("domain") or "").strip().lower()
        if domain and not domain.startswith("#"):
            rows[domain] = row
    return rows


def _load(root: Path) -> Knowledge:
    sources = load_sources(root)
    categories: dict[str, CategoryInfo] = {}
    rules: dict[str, Rule] = {}
    for p in rule_files(root):
        rf = RuleFile(**(_read_yaml(p) or {}))
        categories[rf.category.code] = rf.category
        for r in rf.rules:
            if r.category is None:
                r.category = rf.category.code
            rules[r.id] = r
    k = Knowledge(root=root, categories=categories, rules=rules, sources=sources, version=knowledge_version(root),
                  risky_domains=load_risky_domains(root))
    for r in rules.values():
        k.patterns[r.id] = [re.compile(s) for s in r.signals]
        k.strong_patterns[r.id] = [re.compile(s) for s in r.strong_signals]
    return k


@dataclass
class Problem:
    level: str  # error, warning
    where: str
    message: str

    def __str__(self) -> str:
        return f"[{self.level}] {self.where}: {self.message}"


def check_knowledge(root: Path, labels_path: Path | None = None, strict: bool = False) -> list[Problem]:
    problems: list[Problem] = []
    err = lambda where, msg: problems.append(Problem("error", where, msg))  # noqa: E731
    warn = lambda where, msg: problems.append(Problem("error" if strict else "warning", where, msg))  # noqa: E731

    try:
        sources = load_sources(root)
    except KnowledgeError as e:
        return [Problem("error", "sources", str(e))]
    for ref, s in sources.items():
        if s.is_todo:
            warn(f"sources/{ref}", "text is a TODO placeholder")
        elif not s.verified:
            if s.text_sha256 and hashlib.sha256(s.text.encode()).hexdigest() != s.text_sha256:
                err(f"sources/{ref}", "text differs from text_sha256 recorded at fetch time")
            warn(f"sources/{ref}", "not verified by a person yet (verified: false)")

    files = rule_files(root)
    if not files:
        err("rules", "no rule files")
    codes: dict[str, tuple[CategoryInfo, Path]] = {}
    per_code: dict[str, int] = {}
    rules: dict[str, tuple[Rule, Path]] = {}
    for p in files:
        name = p.relative_to(root / "rules").as_posix()
        try:
            rf = RuleFile(**(_read_yaml(p) or {}))
        except (ValidationError, KnowledgeError, TypeError) as e:
            err(name, str(e))
            continue
        code = rf.category.code
        if not re.fullmatch(r"[A-Z][A-Z_]+", code) or code == OTHER:
            err(name, f"bad category code {code!r}")
        if code in codes and codes[code][0] != rf.category:
            err(name, f"category {code} is defined differently in {codes[code][1].relative_to(root / 'rules')}; "
                      "files sharing a category must repeat the same category block")
        codes.setdefault(code, (rf.category, p))
        per_code[code] = per_code.get(code, 0) + len(rf.rules)
        if not rf.rules:
            warn(name, "no rules")
        for r in rf.rules:
            where = f"{name}:{r.id}"
            if r.id in rules:
                err(where, f"duplicate rule id (also in {rules[r.id][1].relative_to(root / 'rules')})")
            rules[r.id] = (r, p)
            if r.category not in (None, code):
                err(where, f"category {r.category} does not match file category {code}")
            if not re.fullmatch(rf"{code}_\d{{2,3}}", r.id):
                err(where, f"rule id must look like {code}_01")
            for ref in r.source_refs + ([r.fine_ref] if r.fine_ref else []):
                if ref not in sources:
                    err(where, f"unknown source {ref!r}")
            if not r.source_refs:
                err(where, "no source_refs")
            for f in r.features:
                if f not in KNOWN_FEATURES:
                    err(where, f"unknown feature {f!r}; known: {sorted(KNOWN_FEATURES)}")
            compiled = []
            for s in r.signals + r.strong_signals:
                if has_cyrillic(s):
                    err(where, f"signal {s!r} has Cyrillic letters; signals match the canonical Latin form")
                try:
                    compiled.append(re.compile(s))
                except re.error as e:
                    err(where, f"bad regex {s!r}: {e}")
            if len(compiled) == len(r.signals + r.strong_signals):
                for text in r.signal_tests.positive:
                    if not any(rx.search(canon_text(text)) for rx in compiled):
                        err(where, f"positive signal test does not match: {text!r}")
                for text in r.signal_tests.negative:
                    hit = [rx.pattern for rx in compiled if rx.search(canon_text(text))]
                    if hit:
                        err(where, f"negative signal test matches {hit}: {text!r}")

    for code, n in per_code.items():
        if not 1 <= n <= 12:
            warn(f"category {code}", f"{n} rules (expected 3-8)")
    known_codes = set(codes) | {OTHER}
    for r, p in rules.values():
        for c in r.always_check_in:
            if c != "*" and c not in known_codes:
                err(f"{p.relative_to(root / 'rules').as_posix()}:{r.id}", f"always_check_in has unknown category {c!r}")
    problems.extend(_check_risky_domains(root))
    problems.extend(_check_precedents(root))

    if labels_path is not None and labels_path.exists():
        problems.extend(_leakage(rules, root, labels_path))
    return problems


def _check_risky_domains(root: Path) -> list[Problem]:
    path = root / "registries" / "risky_domains.csv"
    if not path.exists():
        return []
    problems = []
    rows = read_csv(path)
    needed = {"domain", "category", "note", "source_url", "verified"}
    if rows and not needed <= set(rows[0]):
        return [Problem("error", path.name, f"columns must include {sorted(needed)}")]
    for n, row in enumerate(rows, start=2):
        domain = (row.get("domain") or "").strip()
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain):
            problems.append(Problem("error", f"{path.name}:{n}", f"bad domain {domain!r}"))
        if not (row.get("source_url") or "").startswith("https://"):
            problems.append(Problem("warning", f"{path.name}:{n}", f"{domain}: no source_url"))
    return problems


PRECEDENT_KINDS = ("company", "page")


def _check_precedents(root: Path) -> list[Problem]:
    """knowledge/precedents/*.yaml: a `precedents` list whose entries have a string name, kind company or
    page, an https source_url, verified true/false, optionally active true/false, and a decision_date
    that is a string or null (an unquoted YAML date is not: it would load as a date object)."""
    base = root / "precedents"
    problems: list[Problem] = []
    for path in sorted(base.glob("*.yaml")) if base.is_dir() else []:
        file = f"precedents/{path.name}"
        try:
            data = _read_yaml(path)
        except (KnowledgeError, UnicodeDecodeError) as e:
            problems.append(Problem("error", file, str(e)))
            continue
        if data is None:
            continue
        rows = data.get("precedents") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            problems.append(Problem("error", file, "must be a mapping with a `precedents` list"))
            continue
        for n, row in enumerate(rows, start=1):
            where = f"{file}#{n}"
            if not isinstance(row, dict):
                problems.append(Problem("error", where, "a precedent must be a mapping"))
                continue
            name = row.get("name")
            if not isinstance(name, str) or not name.strip():
                problems.append(Problem("error", where, f"name must be a non-empty string, got {name!r}"))
            else:
                where = f"{where} ({name.strip()})"
            if row.get("kind") not in PRECEDENT_KINDS:
                problems.append(Problem("error", where, f"kind must be company or page, got {row.get('kind')!r}"))
            url = row.get("source_url")
            if not isinstance(url, str) or not re.fullmatch(r"https://\S+", url):
                problems.append(Problem("error", where, f"source_url must be an https URL, got {url!r}"))
            if not isinstance(row.get("verified"), bool):
                problems.append(Problem("error", where, f"verified must be true or false, got {row.get('verified')!r}"))
            if "active" in row and not isinstance(row["active"], bool):
                problems.append(Problem("error", where, f"active must be true or false, got {row['active']!r}"))
            date = row.get("decision_date")
            if date is not None and not isinstance(date, str):
                problems.append(Problem("error", where, f"decision_date must be a string (quote it) or null, "
                                                        f"got {date!r}"))
    return problems


def _leakage(rules: dict, root: Path, labels_path: Path) -> list[Problem]:
    """Evaluation items must never appear in rule examples or tests. labels_path is the eval folder
    (every batch_*/labels.csv plus a legacy labels.csv) or a single labels file."""
    from yadro.evaluation import EvalError, labelled_texts

    try:
        texts = [canon_text(t) for t in labelled_texts(labels_path) if t and t.strip()]
    except EvalError as e:
        return [Problem("error", str(labels_path), f"evaluation labels unreadable: {e}")]
    if not texts:
        return []
    problems = []
    for r, p in rules.values():
        samples = r.examples_violation + r.examples_ok + r.signal_tests.positive + r.signal_tests.negative
        for sample in samples:
            cs = canon_text(sample)
            if len(cs) < 20:
                continue
            for t in texts:
                if fuzz.partial_ratio(cs, t) >= 90:
                    problems.append(Problem("error", f"{p.name}:{r.id}",
                                            f"example overlaps a labelled evaluation item: {sample[:60]!r}"))
                    break
    return problems


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))
