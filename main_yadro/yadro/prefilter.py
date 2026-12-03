"""Deterministic checks: features before classification, rule selection after it."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from yadro.extract.text import canon_text, language_stats
from yadro.knowledge import Knowledge
from yadro.material import ChunkData

FOREIGN_CURRENCY = re.compile(
    r"\$\s?\d|\d[\d\s.,]*\s?\$|\bUSD\b|\bEUR\b|€|\bу\.\s?е\.|\by\.\s?e\.|\bдоллар\w*|\bdollar\w*|\bевро\b"
    r"|\bevro\b|\bруб(?:лей|ля|\.)|\brubl\w*|₽",
    re.IGNORECASE,
)
_MARKER_LINE = re.compile(r"(?:^|\s)(?:na pravah reklami|ijtimoiy reklama|reklama)$")
# Over the canonical form: an amount of money next to an income word, or a per-day/month rate.
INCOME_PROMISE = re.compile(
    r"\d+ ?(?:\$|dollar\w*|som|sum|usdt|trx) ?(?:\w+ ){0,3}(?:daromad|daromat|foyda|ishlab|doxod|pribil|zarabot)\w*"
    r"|\b(?:daromad|daromat|foyda|doxod|pribil)\w* (?:\w+ ){0,3}\d+ ?(?:\$|dollar\w*|usdt|trx)"
    r"|\b(?:oyiga|kuniga|haftasiga|har oyda|har kuni|v mesyats|v den|v nedelyu) \d+ ?(?:\$|dollar\w*|usdt|trx|%)"
    r"|\bpassiv\w* (?:daromad|doxod)\w*"
)
INSTALLER_EXT = ("apk", "xapk", "apks", "apkm", "aab", "ipa", "exe", "msi", "bat", "cmd", "scr", "jar", "zip", "rar",
                 "7z", "dmg", "iso")


@dataclass
class Features:
    language: dict
    foreign_currency: list[str] = field(default_factory=list)  # (snippet) per hit, original text
    ad_marker: str | None = None  # "reklama" | "ijtimoiy" | None
    signal_hits: dict[str, list[str]] = field(default_factory=dict)  # rule_id -> [chunk:match]
    strong_hits: dict[str, list[str]] = field(default_factory=dict)
    income_promise: list[str] = field(default_factory=list)  # chunk: match
    ref_links: list[str] = field(default_factory=list)  # from the door's entities
    affiliate_ids: list[str] = field(default_factory=list)
    promo_codes: list[str] = field(default_factory=list)
    installer_files: list[str] = field(default_factory=list)
    risky_domains: list[str] = field(default_factory=list)  # domains found in registries/risky_domains.csv

    @property
    def flags(self) -> dict[str, bool]:
        shares = self.language.get("shares") or {}
        uz = shares.get("uz-latn", 0) + shares.get("uz-cyrl", 0)
        foreign = shares.get("ru", 0) + shares.get("en", 0)
        return {
            "foreign_currency": bool(self.foreign_currency),
            "no_state_language": bool(self.language.get("words")) and not self.language.get("has_state_language"),
            "mixed_language": uz >= 0.2 and foreign >= 0.25,
            "ad_marker": self.ad_marker is not None,
            "ref_link": bool(self.ref_links or self.affiliate_ids),
            "promo_code": bool(self.promo_codes),
            "income_promise": bool(self.income_promise),
            "risky_domain": bool(self.risky_domains),
            "installer_file": bool(self.installer_files),
        }

    def to_json(self) -> dict:
        return {"language": self.language, "foreign_currency": self.foreign_currency[:10],
                "ad_marker": self.ad_marker, "signal_hits": self.signal_hits, "strong_hits": self.strong_hits,
                "income_promise": self.income_promise[:5], "ref_links": self.ref_links[:5],
                "affiliate_ids": self.affiliate_ids[:5], "promo_codes": self.promo_codes[:10],
                "installer_files": self.installer_files[:5], "risky_domains": self.risky_domains[:5],
                "flags": self.flags}


_PAREN_MARKER = re.compile(r"\(\s*(?:reklama|реклама)\s*\)", re.IGNORECASE)  # gazeta.uz: "... (реклама)."
_TAIL_MARKER = re.compile(r"[.!?…»”\"]\s*(?:reklama|реклама)\s*$", re.IGNORECASE)  # "... Qulay yashang. Reklama"


def find_ad_marker(text: str) -> str | None:
    """Channels mark paid posts at the end ("Reklama", "(реклама)", "#reklama"); news *about*
    advertising mentions the word inside sentences, so only the last lines count."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for ln in lines[-4:]:
        c = canon_text(ln)
        if len(c) <= 40 and _MARKER_LINE.search(c):
            return "ijtimoiy" if "ijtimoiy" in c else "reklama"
        if _PAREN_MARKER.search(ln) or _TAIL_MARKER.search(ln):
            return "reklama"
    if re.search(r"#(?:reklama|реклама)\b", text or "", re.IGNORECASE):
        return "reklama"
    return None


# Sponsor markers count only for the channel tier policy (which posts of an "off" channel still get analysed);
# the analysis itself keeps using find_ad_marker, so adding them here changes no analysis result.
_SPONSOR_LINE = re.compile(r"^(?:homiy|xomiy|homiylik asosida|xomiylik asosida)(?: \w+){0,3}$")
_SPONSOR_ANY = re.compile(r"homiylik asosida|xomiylik asosida")
_SPONSOR_TAG = re.compile(r"#(?:homiy|ҳомий|хомий)\w*", re.IGNORECASE)


def policy_ad_marker(text: str) -> str | None:
    """find_ad_marker plus sponsor markers ("Homiy", "#homiy", "homiylik asosida") in the last lines."""
    marker = find_ad_marker(text)
    if marker:
        return marker
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for ln in lines[-4:]:
        c = canon_text(ln)
        if (len(c) <= 40 and _SPONSOR_LINE.search(c)) or _SPONSOR_ANY.search(c):
            return "homiy"
    if _SPONSOR_TAG.search(text or ""):
        return "homiy"
    return None


def risky_domain_match(domain: str, risky: dict) -> str | None:
    """'app.lbxinfo.org' -> 'lbxinfo.org' when the parent domain is listed."""
    parts = (domain or "").lower().strip(".").split(".")
    for n in range(len(parts) - 1):
        candidate = ".".join(parts[n:])
        if candidate in risky:
            return candidate
    return None


def is_installer(file_name: str) -> bool:
    name = (file_name or "").strip().lower()
    return "." in name and name.rsplit(".", 1)[1].strip() in INSTALLER_EXT


def _entity_features(f: Features, entities, knowledge: Knowledge) -> None:
    for e in entities or ():
        etype, value = e.type, e.value
        if etype == "ref_link":
            f.ref_links.append(value)
        elif etype == "affiliate_id":
            f.affiliate_ids.append(value)
        elif etype == "promo_code":
            f.promo_codes.append(value)
        elif etype == "file_name" and is_installer(value):
            f.installer_files.append(value)
        elif etype == "domain":
            hit = risky_domain_match(value, knowledge.risky_domains)
            if hit and hit not in f.risky_domains:
                f.risky_domains.append(hit)
    for name in ("ref_links", "affiliate_ids", "promo_codes", "installer_files"):
        setattr(f, name, list(dict.fromkeys(getattr(f, name))))


def features(chunks: list[ChunkData], knowledge: Knowledge, entities=None) -> Features:
    """entities: the door's EntityRef list for the item (ref links, promo codes, domains ...)."""
    texts = [c.text for c in chunks if c.text]
    language = language_stats("\n".join(texts))
    f = Features(language=language)
    _entity_features(f, entities, knowledge)
    for c in chunks:
        for m in FOREIGN_CURRENCY.finditer(c.text or ""):
            f.foreign_currency.append(f"{c.source_id}: {m.group(0).strip()}")
        if c.canon.text:
            m = INCOME_PROMISE.search(c.canon.text)
            if m:
                f.income_promise.append(f"{c.source_id}: {m.group(0)}")
    post = next((c.text for c in chunks if c.source_id == "post_text"), "")
    f.ad_marker = find_ad_marker(post)
    for rule in knowledge.active_rules():
        for c in chunks:
            # Image descriptions count for candidate selection too (a bottle with no text on it),
            # but only real text can trigger the "strong" shortcut.
            targets = [(c.source_id, c.canon.text), (f"{c.source_id} (tasvir)", c.visual_canon.text)]
            for label, ctext in targets:
                if not ctext:
                    continue
                for rx in knowledge.patterns.get(rule.id, []):
                    m = rx.search(ctext)
                    if m:
                        f.signal_hits.setdefault(rule.id, []).append(f"{label}: {m.group(0)}")
                if label != c.source_id:
                    continue
                for rx in knowledge.strong_patterns.get(rule.id, []):
                    m = rx.search(ctext)
                    if m:
                        f.strong_hits.setdefault(rule.id, []).append(f"{label}: {m.group(0)}")
    return f


@dataclass
class Selection:
    candidates: list[str]
    run_legal: bool
    reason: str


def minimal_rules(f: Features, knowledge: Knowledge, gate: str, min_severity: str) -> Selection:
    severities = {"high", "medium"} if min_severity == "medium" else {"high"}
    promotion = f.ad_marker == "reklama" or bool(f.ref_links or f.affiliate_ids or f.promo_codes)
    flags = f.flags
    risk_features = {name for name in ("income_promise", "risky_domain") if flags[name]}
    candidates = [
        rule.id for rule in knowledge.active_rules()
        if rule.severity_for(gate) in severities
        and (rule.id in f.strong_hits or (promotion and rule.id in f.signal_hits)
             or risk_features.intersection(rule.features))
    ]
    return Selection(candidates, bool(candidates), "minimal: risk signal" if candidates else "minimal: local screening")


def select_rules(f: Features, knowledge: Knowledge, is_ad: bool | None, ad_confidence: float | None,
                 categories: list[str], min_ad_confidence: float) -> Selection:
    flags = f.flags
    cats = set(categories or [])
    candidates = []
    for rule in knowledge.active_rules():
        triggered = (rule.id in f.signal_hits or rule.id in f.strong_hits
                     or any(flags.get(name) for name in rule.features))
        if not triggered and is_ad:
            for c in rule.always_check_in:
                if c == "*" or c in cats:
                    triggered = True
                    break
        if triggered:
            candidates.append(rule.id)
    if not candidates:
        return Selection([], False, "no candidate rules")
    confident_ad = bool(is_ad) and (ad_confidence or 0) >= min_ad_confidence
    if confident_ad:
        return Selection(candidates, True, "ad")
    if f.ad_marker:
        return Selection(candidates, True, f"ad marker ({f.ad_marker})")
    if f.strong_hits:
        return Selection(candidates, True, "strong signal: " + ", ".join(sorted(f.strong_hits)))
    reason = "not an ad" if is_ad is False else f"ad confidence {ad_confidence} below {min_ad_confidence}"
    return Selection(candidates, False, reason)

