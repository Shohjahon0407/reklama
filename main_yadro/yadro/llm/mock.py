"""Deterministic offline provider for tests and dry runs. Every call is recorded in `calls`.

Handlers can be replaced per stage: a handler gets the LLMRequest and returns a dict (the
answer), a str (raw text, e.g. broken JSON) or raises a ProviderError.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from yadro.llm.base import ImagePart, LLMRequest, ProviderResult, TextPart, Usage

Handler = Callable[[LLMRequest], "dict | str"]

_CATEGORY_HINTS = {
    "GAMBLING": r"1xbet|melbet|mostbet|kazino|казино|bukmeker|букмекер|stavka qo|ставки на",
    "FINANCE": r"kredit|кредит|nasiya|насия|рассрочк|foizsiz|mikroqarz|depozit|депозит",
    "PROHIBITED_GOODS": r"pivo|пиво|aroq|водк|sigaret|сигарет|vape|вейп|nikotin|никотин",
    "LICENSE_REGISTRY": r"umra|умра|litsenziya|лицензи|ulushli|kvartira|квартир",
}
_AD_HINTS = r"reklama|реклама|aksiya|акция|chegirma|скидк|buyurtma|заказ|narxi|цена|\$|so'm|сум"
# Only umra is mapped: other services would start registry checks in tests that do not expect them.
_SERVICE_HINTS = (("umra", r"umra|умра|\bhajj?\b|ҳаж"),)
_LICENSE_MENTION = r"(?:litsenziya|лицензия)\s*(?:raqami\s*)?(?:№|#)\s*[\w\-/ ]{1,20}\d"


def material_text(request: LLMRequest) -> str:
    return "\n".join(p.text for p in request.parts if isinstance(p, TextPart))


def material_chunks(text: str) -> list[tuple[str, str]]:
    """[(source_id, text)] from the `[source_id]` headers the pipeline writes into the material."""
    out = []
    for m in re.finditer(r"^\[([a-z_]+(?::[0-9a-f]+(?:#\d+)?)?)\]\n(.*?)(?=^\[[a-z_]+(?::|\])|^</material|\Z)",
                         text, re.M | re.S):
        out.append((m.group(1), m.group(2).strip()))
    return out


def default_classify(request: LLMRequest) -> dict:
    raw = material_text(request)
    text = raw.lower()
    cats = [code for code, rx in _CATEGORY_HINTS.items() if re.search(rx, text)]
    is_ad = bool(re.search(_AD_HINTS, text)) or bool(cats)
    service = next((s for s, rx in _SERVICE_HINTS if re.search(rx, text)), "none") if is_ad else "none"
    lic = re.search(_LICENSE_MENTION, raw, re.IGNORECASE) if is_ad else None
    return {"is_ad": is_ad, "ad_confidence": 0.9 if is_ad else 0.15, "categories": cats or (["OTHER"] if is_ad else []),
            "advertiser_name": None, "advertiser_type": "unknown", "license_claimed": lic is not None,
            "license_text": lic.group(0) if lic else None, "service_requires_license": service,
            "reason": "mock classification"}


def default_vision(request: LLMRequest) -> dict:
    images = [p for p in request.parts if isinstance(p, ImagePart)]
    if "frames" in request.schema.get("properties", {}):
        return {"frames": [{"frame": n, "text": f"MOCK FRAME {n} {img.sha256[:8]}", "visual_description": "mock frame"}
                           for n, img in enumerate(images)]}
    sha = images[0].sha256[:8] if images else "none"
    return {"text": f"MOCK OCR {sha}", "visual_description": "mock image", "languages": ["uz-latn"],
            "brands": [], "has_price": False}


def default_legal(request: LLMRequest) -> dict:
    text = material_text(request)
    rule_ids = re.findall(r"^RULE ([A-Z][A-Z0-9_]+):", text, re.M)
    chunks = [(sid, body) for sid, body in material_chunks(text) if body]
    if not rule_ids or not chunks:
        return {"violations": [], "no_violation_rules": rule_ids, "notes": "mock: nothing to check"}
    sid, body = chunks[0]
    quote = body.split("\n")[0][:60]
    return {"violations": [{"rule_id": rule_ids[0], "evidence_quote": quote, "evidence_source": sid,
                            "explanation": "Mock: shubhali ifoda.", "confidence": 0.8}],
            "no_violation_rules": rule_ids[1:], "notes": None}


def default_summary(request: LLMRequest) -> dict:
    return {"summary_uz": "Mock xulosa: tasdiqlangan buzilish belgilari bor, inspektor tekshirishi tavsiya etiladi."}


class MockProvider:
    name = "mock"

    def __init__(self, handlers: dict[str, Handler] | None = None):
        self.handlers: dict[str, Handler] = {
            "classify": default_classify, "vision": default_vision,
            "legal": default_legal, "legal_minimal": default_legal, "summary": default_summary,
        }
        self.handlers.update(handlers or {})
        self.calls: list[LLMRequest] = []

    def calls_for(self, stage: str) -> list[LLMRequest]:
        return [c for c in self.calls if c.stage == stage]

    async def generate(self, request: LLMRequest) -> ProviderResult:
        self.calls.append(request)
        answer = self.handlers[request.stage](request)
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        tokens_in = (len(request.system) + len(material_text(request))) // 4 + 258 * sum(
            isinstance(p, ImagePart) for p in request.parts)
        return ProviderResult(text=text, usage=Usage(tokens_in=tokens_in, tokens_out=len(text) // 4),
                              model=request.model, finish_reason="STOP")
