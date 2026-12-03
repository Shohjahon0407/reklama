from __future__ import annotations

import re
import unicodedata

from selectolax.lexbor import LexborNode

_BLOCK_TAGS = {"div", "p", "blockquote", "pre", "ul", "ol", "li", "h1", "h2", "h3", "h4", "table", "tr"}
_SKIP_TAGS = {"script", "style", "svg"}


def html_to_text(node: LexborNode | None) -> str:
    """Telegram rich text -> plain text keeping line breaks and emoji.

    Emoji are rendered as <i class="emoji"><b>😀</b></i>, so plain descent keeps the character.
    """
    if node is None:
        return ""
    parts: list[str] = []
    _walk(node, parts, is_root=True)
    text = "".join(parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _walk(node: LexborNode, parts: list[str], is_root: bool = False) -> None:
    tag = node.tag
    if tag == "-text":
        parts.append(node.text_content or "")
        return
    if tag in _SKIP_TAGS or tag == "-comment":
        return
    if tag == "br":
        parts.append("\n")
        return
    block = tag in _BLOCK_TAGS and not is_root
    if block and parts and not parts[-1].endswith("\n"):
        parts.append("\n")
    child = node.child
    while child is not None:
        _walk(child, parts)
        child = child.next
    if block and parts and not parts[-1].endswith("\n"):
        parts.append("\n")


def clean_inline(node: LexborNode | None) -> str | None:
    if node is None:
        return None
    text = re.sub(r"\s+", " ", html_to_text(node)).strip()
    return text or None


_COUNT_RE = re.compile(r"(\d[\d\s.,]*)\s*([KMB])?(?![A-Za-z])", re.IGNORECASE)
_MULT = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}


def parse_count(raw: str | None) -> int | None:
    """'3.74K' -> 3740, '2.4M' -> 2400000, '71 151' -> 71151, '1,234' -> 1234."""
    if not raw:
        return None
    m = _COUNT_RE.search(raw.replace("\xa0", " "))
    if not m:
        return None
    number, suffix = m.group(1).strip(), (m.group(2) or "").upper()
    if suffix:
        number = number.replace(" ", "").replace(",", ".")
        try:
            return int(round(float(number) * _MULT[suffix]))
        except ValueError:
            return None
    digits = re.sub(r"[^\d]", "", number)
    return int(digits) if digits else None


_STYLE_URL_RE = re.compile(r"background-image:\s*url\(['\"]?([^'\")]+)['\"]?\)")


def style_url(style: str | None) -> str | None:
    if not style:
        return None
    m = _STYLE_URL_RE.search(style)
    if not m:
        return None
    url = m.group(1)
    if url.startswith("data:"):
        return None  # inline placeholder (e.g. sticker shimmer), not the media itself
    return "https:" + url if url.startswith("//") else url


def style_px(style: str | None, prop: str) -> float | None:
    if not style:
        return None
    m = re.search(rf"(?:^|;)\s*{prop}\s*:\s*([\d.]+)(px|%)", style)
    return float(m.group(1)) if m else None


def parse_duration(raw: str | None) -> int | None:
    """'6:09' -> 369, '1:02:03' -> 3723."""
    if not raw:
        return None
    parts = raw.strip().split(":")
    if not all(p.isdigit() for p in parts):
        return None
    total = 0
    for p in parts:
        total = total * 60 + int(p)
    return total


def normalize_for_hash(text: str) -> str:
    text = unicodedata.normalize("NFC", text or "")
    return re.sub(r"\s+", " ", text).strip()


_CYR_UZ_ONLY = set("ўқғҳЎҚҒҲ")


def language_hint(text: str) -> str | None:
    """Rough script-based guess: uz-latn, uz-cyrl, ru, mixed. None for too little text."""
    cyr = lat = 0
    has_uz_cyr = False
    for ch in text:
        if "\u0400" <= ch <= "\u04ff":
            cyr += 1
            if ch in _CYR_UZ_ONLY:
                has_uz_cyr = True
        elif (ch.isalpha() and ch.isascii()) or ch in "ʻʼ‘’şçöüğŞÇÖÜĞ":
            lat += 1
    total = cyr + lat
    if total < 10:
        return None
    if min(cyr, lat) / total > 0.25:
        return "mixed"
    if cyr > lat:
        return "uz-cyrl" if has_uz_cyr else "ru"
    return "uz-latn"
