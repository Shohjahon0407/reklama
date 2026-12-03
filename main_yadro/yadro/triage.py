"""Deterministic triage before any paid model call: how much analysis an item deserves.

  full   the whole pipeline (media extraction, classification, legal check)
  cheap  classification of the post text only (no OCR, no transcription); the item is escalated to
         full when it looks like an ad or a strong rule signal / ad marker is found
  skip   no model call at all; only items without media whose text is empty or reads as pure news
         or a plain repost. Items with media are never skipped.

A strong signal (promo code, referral link, installer file, "$ ... daromad", "kafolat", "100%",
"nasiya", "chegirma ... gacha", "davolaydi", "umra", a rule's strong signal, an ad marker, a precedent)
sends the item straight to full. Otherwise an ad-likelihood score 0-100 decides.

control_pct of the skips (sha256(item_id) % 100 < control_pct) still run in full: that sample measures
how often triage throws away an ad (`python -m yadro stats`).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from main_yadro.core_contract import CoreInput
from yadro.extract.text import canon_text
from yadro.knowledge import Knowledge
from yadro.prefilter import find_ad_marker, is_installer

TIERS = ("skip", "cheap", "full")
FULL_SCORE = 60
CHEAP_SCORE = 25
SHORT_TEXT = 120  # characters of canonical text: an image with this little text is a banner

_INCOME = r"(?:daromad|daromat|foyda|ishlab|doxod|pribil|zarabot)\w*"
_MONEY = r"(?:\$|\bdollar\w*|\busdt\b)"
STRONG_TEXT: list[tuple[str, re.Pattern]] = [
    ("dollar+daromad", re.compile(rf"{_MONEY}.{{0,40}}\b{_INCOME}|\b{_INCOME}.{{0,40}}{_MONEY}")),
    ("kafolat", re.compile(r"\bkafolat\w*|\bgarantir\w*")),
    ("100%", re.compile(r"\b100 ?%")),
    ("nasiya", re.compile(r"\bnasiya\w*|\brassrochk\w*|\bbolib tola\w*|\bmuddatli tolov\w*")),
    ("chegirma..gacha", re.compile(r"\bchegirma\w*.{0,40}\bgacha\b|\bgacha (?:\w+ ){0,2}chegirma\w*")),
    ("davolaydi", re.compile(r"\bdavola\w*|\blechit\w*|\bizlech\w*|\bvylech\w*")),
    ("umra", re.compile(r"\bumra\w*|\bumrah\b")),
]
COMMERCIAL = re.compile(
    r"\b(?:narx\w*|sotiladi|sotamiz|sotuv\w*|sotib ol\w*|xarid\w*|chegirma\w*|aksiya\w*|bonus\w*|buyurtma\w*"
    r"|yetkazib\w*|dostavk\w*|zakaz\w*|skidk\w*|tsena|tseni|kupit\w*|prodaj\w*|prodayu|arzon\w*|optom"
    r"|tolov\w*|bepul\w*|sovga\w*|yutib ol\w*|konkurs\w*|rozigrish\w*|murojaat\w*|batafsil\w*|manzil\w*"
    r"|royxatdan\w*|registrats\w*|vakansiya\w*|promokod\w*|pramokod\w*|kupon\w*|lichka\w*|obuna bol\w*"
    r"|qabul qilamiz|ish orinlari|sotuvda|dokon\w*|magazin\w*)\b"
)
PRICE = re.compile(r"\d+ ?(?:som|sum|ming|mln|million|\$|usd|rubl\w*|rub)\b")
CATEGORY_POINTS = {
    "gambling": 35, "fraud_invest": 35, "health": 25,
    "retail": 15, "retail_control": 15, "finance": 15, "real_estate": 15,
    "education": 10, "telecom": 10, "transport": 10, "blogger": 10, "tech": 5,
    "news": 0, "business_news": 0, "sport": 0,
}
NEWS_CATEGORIES = {"news", "business_news", "sport"}
STRONG_ENTITIES = ("promo_code", "ref_link", "affiliate_id")


@dataclass
class Triage:
    tier: str
    score: int
    reasons: list[str] = field(default_factory=list)
    control: bool = False
    precedent_hits: list[dict] = field(default_factory=list)

    @property
    def runs_full(self) -> bool:
        return self.tier == "full" or self.control


def is_control(item_id: str, pct: int) -> bool:
    return int(hashlib.sha256(item_id.encode()).hexdigest(), 16) % 100 < pct


def _text(item: CoreInput) -> str:
    parts = [item.text or ""]
    for b in item.extras.get("buttons") or []:
        parts.append((b or {}).get("text") or "")
    lp = item.extras.get("link_preview") or {}
    parts.extend(str(lp.get(k) or "") for k in ("site_name", "title", "description"))
    return "\n".join(p for p in parts if p)


def triage(item: CoreInput, knowledge: Knowledge, precedent_hits: list[dict] | None = None,
           control_pct: int = 5) -> Triage:
    if item.gate == "tv":
        # the door found it in an ad break, and each unique spot reaches the core only once
        return Triage("full", 100, ["tv spot: one full analysis per unique creative"],
                      precedent_hits=list(precedent_hits or []))
    ctext = canon_text(_text(item))
    has_text = bool(ctext.strip())
    visual_media = [m for m in item.media if m.type in ("image", "video")]
    missing_visual = [m for m in item.missing_media if m.type in ("image", "video")]
    has_media = bool(item.media or item.missing_media)
    types = {e.type for e in item.entities}

    strong: list[str] = []
    for etype in STRONG_ENTITIES:
        if etype in types:
            strong.append(f"entity:{etype}")
    installers = [e.value for e in item.entities if e.type == "file_name" and is_installer(e.value)]
    if installers:
        strong.append(f"installer:{installers[0]}")
    for label, rx in STRONG_TEXT:
        if rx.search(ctext):
            strong.append(f"text:{label}")
    for rule in knowledge.active_rules():
        if any(rx.search(ctext) for rx in knowledge.strong_patterns.get(rule.id, [])):
            strong.append(f"rule:{rule.id}")
    marker = find_ad_marker(item.text or "")
    if marker:
        strong.append(f"ad_marker:{marker}")
    for hit in precedent_hits or []:
        strong.append(f"precedent:{hit['name']}")
    if strong:
        return Triage("full", 100, strong, precedent_hits=list(precedent_hits or []))

    if not has_text and not has_media:
        return _maybe_control(Triage("skip", 0, ["empty: no text, no media"]), item, control_pct)

    score, reasons = 0, []
    commercial = sorted(set(COMMERCIAL.findall(ctext)))
    if commercial:
        pts = min(32, 8 * len(commercial))
        score += pts
        reasons.append(f"commercial words +{pts}: {', '.join(commercial[:4])}")
    if PRICE.search(ctext):
        score += 15
        reasons.append("price +15")
    username = ((item.source or {}).get("username") or "").lower()
    forward = (item.extras.get("forwarded_from") or "").lower()
    mentions = {e.value.lstrip("@").lower() for e in item.entities if e.type == "tg_username"}
    mentions -= {username, forward.lstrip("@")}
    contacts = []
    if "phone" in types:
        contacts.append(("phone", 15))
    if mentions:
        contacts.append(("@username", 10))
    if "url" in types:
        contacts.append(("link", 10))
    if "button_url" in types:
        contacts.append(("button", 15))
    for name, pts in contacts:
        score += pts
        reasons.append(f"{name} +{pts}")
    category = (item.extras.get("source_category") or "").lower()
    cat_pts = CATEGORY_POINTS.get(category, 5)
    if cat_pts:
        score += cat_pts
        reasons.append(f"channel category {category or '-'} +{cat_pts}")
    if has_media:
        score += 10
        reasons.append("media +10")
    is_repost = bool(item.extras.get("forwarded_from")) or "forward_source" in types
    if is_repost and not commercial:
        score -= 30
        reasons.append("repost without commercial words -30")
    if (category in NEWS_CATEGORIES and len(ctext) >= 400 and not commercial and not contacts
            and not PRICE.search(ctext)):
        score -= 25
        reasons.append("long news text -25")
    score = max(0, min(100, score))

    if (visual_media or missing_visual) and len(ctext) < SHORT_TEXT:
        return Triage("full", max(score, FULL_SCORE), reasons + ["image/video with short text (banner)"])
    if score >= FULL_SCORE:
        return Triage("full", score, reasons)
    if score >= CHEAP_SCORE or has_media:
        return Triage("cheap", score, reasons + (["has media"] if score < CHEAP_SCORE else []))
    return _maybe_control(Triage("skip", score, reasons or ["no ad signals"]), item, control_pct)


def _maybe_control(t: Triage, item: CoreInput, pct: int) -> Triage:
    if pct > 0 and is_control(item.item_id, pct):
        t.control = True
        t.reasons.append(f"control sample ({pct}%)")
    return t
