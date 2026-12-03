"""S2: is it an ad, and which categories."""

from __future__ import annotations

import re
from dataclasses import dataclass

from main_yadro.core_contract import CoreInput
from yadro.extract.text import canon_text
from yadro.knowledge import OTHER, Knowledge
from yadro.llm.base import TextPart
from yadro.llm.gateway import LLMGateway, LLMResult
from yadro.material import ChunkData, wrap
from yadro.prefilter import Features
from yadro.prompts import prompt
from yadro.schemas import ClassifyOut

LICENSE_MENTION = re.compile(
    r"(?:litsenziya\w*|лицензи\w*|licen[cs]e\w*|guvohnoma\w*)\s*(?:raqami|номер|number)?\s*[:\-]?\s*"
    r"(?:№|N[oº°]?\.?|#)\s*[A-ZА-Яa-zа-я]{0,4}[\s\-]?#?\s*\d[\d\-/]*",
    re.IGNORECASE,
)
_LICENSE_WORD = re.compile(r"litsenziya|лицензи|licen[cs]e|guvohnoma", re.IGNORECASE)
_FALLBACK_DEFINITION = (
    "Use the ordinary legal meaning of advertising: information distributed in any form to an "
    "indefinite circle of persons, aimed at attracting attention to an object of advertising and "
    "at forming or maintaining interest in it."
)


@dataclass
class Classification:
    is_ad: bool | None
    ad_confidence: float | None
    categories: list[str]
    advertiser_name: str | None
    reason: str | None
    advertiser_type: str = "unknown"  # company, individual, unknown
    license_claimed: bool = False
    license_text: str | None = None  # the "litsenziya №..." words, verbatim from the material
    service_requires_license: str = "none"  # umra, bank, mfo, lombard, payment, developer, crypto, medical, ...

    @property
    def advertiser_guess(self) -> str | None:
        """Pre-v3 name, still read by legal_check and stored in analyses.advertiser_guess."""
        return self.advertiser_name

    def advertiser(self) -> dict:
        """analyses.advertiser (JSON)."""
        return {"name": self.advertiser_name, "type": self.advertiser_type, "license_claimed": self.license_claimed,
                "license_text": self.license_text, "service": self.service_requires_license}


def ad_definition(knowledge: Knowledge) -> str:
    """The law's own definition of "reklama" (article 5), quoted verbatim when available."""
    src = knowledge.sources.get("reklama_qonuni/modda_005")
    if src and not src.is_todo:
        for para in src.text.split("\n"):
            if re.match(r"\s*reklama\s*[—–-]", para, re.IGNORECASE):
                return f'Definition of advertising, Law O\'RQ-776 article 5 (verbatim, Uzbek):\n"{para.strip()}"'
    return _FALLBACK_DEFINITION


def system_prompt(knowledge: Knowledge) -> str:
    cats = "\n".join(f"- {c.code}: {c.title}. {c.description_for_model}"
                     for c in sorted(knowledge.categories.values(), key=lambda c: c.code))
    cats += f"\n- {OTHER}: any other advertised goods or services."
    return prompt("classify").format(ad_definition=ad_definition(knowledge), categories=cats)


TV_NOTE = ("Material: one spot cut from a TV broadcast (audio transcript and video frames), found because it "
           "sits in an ad break. 'Channel' is the TV channel that aired it. The channel's own programme "
           "announcements and idents are not advertising.")


def context_block(item: CoreInput, f: Features) -> str:
    src = item.source or {}
    lines = [
        f"Gate: {item.gate}",
        f"Channel: {src.get('title') or '-'} (@{src.get('username') or '-'}), "
        f"channel category: {item.extras.get('source_category') or '-'}",
        f"Ad marker found by automatic check: {f.ad_marker or 'no'}",
        f"Languages by word count: {f.language.get('shares') or '-'}",
    ]
    if item.gate == "tv":
        lines.append(TV_NOTE)
    if f.ref_links or f.affiliate_ids:
        lines.append("Referral / affiliate links in the post: "
                     + ", ".join((f.affiliate_ids or f.ref_links)[:3]))
    if f.promo_codes:
        lines.append("Promo codes in the post: " + ", ".join(f.promo_codes[:5]))
    if f.installer_files:
        lines.append("Installer files attached (not downloaded): " + ", ".join(f.installer_files[:3]))
    if f.risky_domains:
        lines.append("Domains from the risky-domain list: " + ", ".join(f.risky_domains[:3]))
    return "\n".join(lines)


async def classify(gateway: LLMGateway, knowledge: Knowledge, item: CoreInput, chunks: list[ChunkData],
                   f: Features, analysis_id: int | None) -> tuple[Classification, LLMResult]:
    parts = [TextPart(context_block(item, f)), TextPart(wrap(chunks))]
    res = await gateway.complete_json("classify", system_prompt(knowledge), parts, ClassifyOut,
                                      analysis_id=analysis_id)
    out = res.data
    known = set(knowledge.category_codes())
    cats = [c for c in dict.fromkeys(out.categories) if c in known]
    if out.is_ad and not cats:
        cats = [OTHER]
    if not out.is_ad:
        cats = []
    conf = min(max(out.ad_confidence, 0.0), 1.0)
    material = "\n".join(c.text for c in chunks)
    license_text = license_mention(out.license_text, material) if out.is_ad else None
    return Classification(
        out.is_ad, conf, cats, (out.advertiser_name or "").strip() or None, out.reason,
        advertiser_type=out.advertiser_type if out.is_ad else "unknown",
        license_claimed=bool(license_text) or bool(out.is_ad and out.license_claimed
                                                   and _LICENSE_WORD.search(material)),
        license_text=license_text,
        # Only an ad advertises a service; a news item about umra is not checked against the umra list.
        service_requires_license=out.service_requires_license if out.is_ad else "none",
    ), res


def license_mention(claimed: str | None, material: str) -> str | None:
    """The model's licence quote if it really is in the material, else the first "litsenziya №..." found
    there; None when the material mentions no licence number."""
    if claimed and claimed.strip():
        c = canon_text(claimed)
        if c and c in canon_text(material):
            return claimed.strip()[:200]
    m = LICENSE_MENTION.search(material)
    return m.group(0).strip() if m else None
