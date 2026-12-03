"""Jurisdiction of a source: is its audience in Uzbekistan?

  uz            Uzbek (Latin or Cyrillic) text, or Russian with Uzbek markers: so'm prices, +998 phones,
                Uzbek cities, .uz domains
  out_of_scope  clearly aimed elsewhere: foreign phone codes (+91, +92, +880 ...), rupees, "India time",
                Devanagari/Bengali script, English-only text without any Uzbek marker
  unknown       not enough evidence either way

Out-of-scope sources are still analysed; reports and stats leave them out unless asked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import delete
from sqlalchemy.orm import sessionmaker

from yadro.db.models import SourceScope
from yadro.extract.text import canon_text, language_stats

UZ_PLACES = re.compile(
    r"\b(?:toshkent\w*|tashkent\w*|ozbekiston\w*|uzbekistan\w*|uzbekiston\w*|samarqand\w*|samarkand\w*"
    r"|buxoro\w*|buxar\w*|bukhara|xorazm\w*|xorezm\w*|urganch\w*|nukus\w*|qoraqalpog\w*|karakalpak\w*"
    r"|andijon\w*|andijan\w*|fargona\w*|fergan\w*|namangan\w*|qashqadaryo\w*|kashkadar\w*|qarshi\w*|karshi"
    r"|surxondaryo\w*|surxandar\w*|termiz\w*|termez\w*|jizzax\w*|djizak\w*|sirdaryo\w*|guliston\w*|navoiy\w*"
    r"|navoi|chilonzor\w*|chilanzar\w*|yunusobod\w*|yunusabad\w*|sergeli\w*|yakkasaroy\w*|olmazor\w*"
    r"|chirchiq\w*|chirchik\w*|angren\w*|olmaliq\w*|almalyk\w*|qoqon\w*|kokand\w*|margilon\w*|margilan\w*)\b"
)
UZS = re.compile(r"\d+ ?(?:som|sum|ming som|mln som|million som)\b|\buzs\b")
FOREIGN_PLACES = re.compile(
    r"\b(?:india|indian|idia time|india time|ist|pakistan\w*|bangladesh\w*|nigeria\w*|kenya\w*|philippin\w*"
    r"|indonesia\w*|brazil\w*|mumbai|delhi|karachi|lahore|dhaka|lagos)\b"
)
FOREIGN_MONEY = re.compile(r"₹|\brupee\w*|\binr\b|\brs\.? ?\d|\bpkr\b|\bbdt\b|\btaka\b|\bnaira\b|\bpeso\w*")
FOREIGN_SCRIPT = re.compile(r"[ऀ-ॿঀ-৿਀-੿؀-؅฀-๿]")
FOREIGN_PHONE_CODES = ("+91", "+92", "+880", "+234", "+254", "+63", "+62", "+55", "+20")
UZ_DOMAIN = re.compile(r"(?:^|\.)uz$")


@dataclass
class ScopeResult:
    scope: str
    uz_score: float
    foreign_score: float
    reasons: list[str] = field(default_factory=list)
    posts_considered: int = 0


def assess(texts: list[str], phones: list[str] = (), domains: list[str] = (), title: str | None = None,
           description: str | None = None) -> ScopeResult:
    """texts: the source's posts (or a landing page's title + description)."""
    header = " ".join(x for x in (title, description) if x)
    raw_all = "\n".join([header, *texts])
    canon_all = canon_text(raw_all)
    stats = language_stats(raw_all)
    shares = stats.get("shares") or {}
    uz_share = shares.get("uz-latn", 0) + shares.get("uz-cyrl", 0)
    en_share = shares.get("en", 0)
    n_posts = len([t for t in texts if t.strip()])

    uz, foreign, reasons = 0.0, 0.0, []
    if uz_share >= 0.2:
        uz += 3
        reasons.append(f"uz words {uz_share:.0%}")
    elif uz_share >= 0.05:
        uz += 1
        reasons.append(f"some uz words {uz_share:.0%}")
    uz_phones = [p for p in phones if p.startswith("+998")]
    if uz_phones:
        uz += 2
        reasons.append(f"+998 phones x{len(uz_phones)}")
    elif "+998" in raw_all or re.search(r"\b998 ?\d{2} ?\d{3}", raw_all):
        uz += 2
        reasons.append("+998 in text")
    if UZS.search(canon_all):
        uz += 2
        reasons.append("so'm prices")
    places = set(UZ_PLACES.findall(canon_all))
    if places:
        uz += 2 if len(places) < 3 else 3
        reasons.append("uz places: " + ", ".join(sorted(places)[:3]))
    uz_domains = sorted({d for d in domains if UZ_DOMAIN.search(d)})
    if uz_domains:
        uz += 1
        reasons.append(".uz domains: " + ", ".join(uz_domains[:3]))

    if en_share >= 0.5 and uz_share < 0.05:
        foreign += 2
        reasons.append(f"english text {en_share:.0%}")
    foreign_phones = [p for p in phones if p.startswith(FOREIGN_PHONE_CODES)]
    if foreign_phones:
        foreign += 3
        reasons.append("foreign phones: " + ", ".join(sorted(set(foreign_phones))[:3]))
    if FOREIGN_MONEY.search(raw_all.lower()):
        foreign += 3
        reasons.append("foreign currency (rupee/...)")
    fplaces = set(FOREIGN_PLACES.findall(canon_all))
    if fplaces:
        foreign += 3
        reasons.append("foreign places/time: " + ", ".join(sorted(fplaces)[:3]))
    if FOREIGN_SCRIPT.search(raw_all):
        foreign += 3
        reasons.append("foreign script (Devanagari/Bengali/...)")

    if not canon_all.strip():
        scope = "unknown"
        reasons.append("no text")
    elif uz >= 3 and uz >= foreign:
        scope = "uz"
    elif foreign >= 3 and uz < 3:
        scope = "out_of_scope"
    else:
        scope = "unknown"
    return ScopeResult(scope, uz, foreign, reasons, n_posts)


def compute_all(Session: sessionmaker, reader, kw: dict, gate: str = "telegram", posts: int = 200) -> list[tuple]:
    """Recomputes source_scope for every source of the door (read-only on the door side)."""
    rows = []
    now = datetime.now(timezone.utc)
    for src in reader.list_sources(**kw):
        items = reader.source_posts(src["id"], limit=posts, **kw)
        phones = [v for it in items for t, v in it["entities"] if t == "phone"]
        domains = [v for it in items for t, v in it["entities"] if t == "domain"]
        res = assess([it["text"] for it in items], phones, domains, title=src.get("title"))
        rows.append((src, res))
    with Session.begin() as s:
        s.execute(delete(SourceScope).where(SourceScope.gate == gate))
        for src, res in rows:
            s.add(SourceScope(gate=gate, username=src["username"].lower(), scope=res.scope, uz_score=res.uz_score,
                              foreign_score=res.foreign_score, reasons=res.reasons,
                              posts_considered=res.posts_considered, computed_at=now))
    return rows
