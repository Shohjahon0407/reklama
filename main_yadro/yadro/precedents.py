"""Precedents: companies and pages the competition committee has already fined (knowledge/precedents/).

A match raises the triage tier to `full` and is stored in analyses.precedent_hits for the panel's
"ilgari jarimaga tortilgan" badge. It is a priority signal, not a verdict, and it never goes into a prompt.

Matching:
- every precedent against the item's identities: channel username and title, forward source, @usernames
  and t.me links, domains — compared in a compact canonical form (Latin, no apostrophes, letters and
  digits only), exactly or with rapidfuzz ratio >= 90 for names of 8+ characters;
- companies also against the post text, as a whole-word sequence (pages are not: their names are often
  generic phrases such as "Umra ziyorati").
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from rapidfuzz import fuzz

from main_yadro.core_contract import CoreInput
from yadro.extract.text import canon_text

FUZZY_MIN_LEN = 8
FUZZY_THRESHOLD = 90
IDENTITY_ENTITIES = {"tg_username": "username", "forward_source": "forward_source", "domain": "domain"}


def compact(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", canon_text(value or ""))


@dataclass(frozen=True)
class Precedent:
    name: str
    kind: str  # company | page
    platform: str | None
    category: str | None
    decision_date: str | None
    source_url: str
    verified: bool
    active: bool
    note: str | None
    key: str
    phrase: re.Pattern | None  # companies: whole-word sequence over canonical text

    def to_hit(self, matched_on: str, value: str, method: str) -> dict:
        return {"name": self.name, "kind": self.kind, "category": self.category,
                "decision_date": self.decision_date, "source_url": self.source_url, "verified": self.verified,
                "matched_on": matched_on, "value": value, "method": method}


class Precedents:
    def __init__(self, items: list[Precedent]):
        self.items = items
        self.active = [p for p in items if p.active and p.key]

    @classmethod
    def load(cls, knowledge_dir: Path) -> Precedents:
        items = []
        base = knowledge_dir / "precedents"
        for path in sorted(base.glob("*.yaml")) if base.exists() else []:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for row in data.get("precedents") or []:
                name = str(row["name"]).strip()
                words = canon_text(name).split()
                phrase = None
                if row.get("kind") == "company" and len(compact(name)) >= FUZZY_MIN_LEN:
                    phrase = re.compile(r"\b" + r" ".join(map(re.escape, words)) + r"\b")
                date = row.get("decision_date")
                items.append(Precedent(
                    name=name, kind=row.get("kind") or "page", platform=row.get("platform"),
                    category=row.get("category"), decision_date=str(date) if date else None,
                    source_url=row.get("source_url") or "", verified=bool(row.get("verified")),
                    active=row.get("active", True) is not False, note=row.get("note"),
                    key=compact(name), phrase=phrase,
                ))
        return cls(items)

    def match(self, item: CoreInput) -> list[dict]:
        identities: list[tuple[str, str]] = []
        src = item.source or {}
        if src.get("username"):
            identities.append(("channel", src["username"]))
        if src.get("title"):
            identities.append(("channel_title", src["title"]))
        for e in item.entities:
            label = IDENTITY_ENTITIES.get(e.type)
            if label:
                identities.append((label, e.value.lstrip("@")))
        if item.extras.get("forwarded_from"):
            identities.append(("forward_source", item.extras["forwarded_from"]))
        text = canon_text(item.text or "")

        hits: dict[str, dict] = {}
        for p in self.active:
            for label, value in identities:
                cv = compact(value)
                if not cv:
                    continue
                if cv == p.key:
                    hits.setdefault(p.name, p.to_hit(label, value, "exact"))
                    break
                if min(len(cv), len(p.key)) >= FUZZY_MIN_LEN and fuzz.ratio(cv, p.key) >= FUZZY_THRESHOLD:
                    hits.setdefault(p.name, p.to_hit(label, value, "fuzzy"))
                    break
            if p.name not in hits and p.phrase is not None and text:
                m = p.phrase.search(text)
                if m:
                    hits[p.name] = p.to_hit("text", m.group(0), "phrase")
        return list(hits.values())
