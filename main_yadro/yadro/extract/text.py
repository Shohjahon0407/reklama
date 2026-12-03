"""Text normalisation, Cyrillic -> Latin transliteration and the canonical matching form.

The original text is never changed; `to_latin` gives a readable Latin copy and `canon` gives the
single form every regex signal, quote check and registry name comparison works on.

Real posts mix four ways of writing Uzbek: Cyrillic (ўқғҳ), the 1995 Latin alphabet with oʻ/gʻ in
several apostrophe variants (ʻ ʼ ‘ ’ ' `), and the newer orthography used by e.g. kun.uz
(ş ç ö ğ: "Toşkent", "uçraşadi", "Özbekiston"). canon() maps all of them onto one ASCII form.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_CYR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "ж": "j", "з": "z", "и": "i", "й": "y", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "x", "ч": "ch", "ш": "sh", "щ": "sh", "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "ё": "yo", "ў": "oʻ", "қ": "q", "ғ": "gʻ", "ҳ": "h", "і": "i", "ї": "yi", "є": "ye",
}
_VOWELS = set("аеёиоуэюяўaeiou")
_SOFT_BEFORE = set("еёюя")
_INVISIBLE = re.compile(r"[​-‏‪-‮⁠-⁤⁦-⁩﻿]")
_APOSTROPHES = "ʻʼ‘’'`´ʹ′ʽ"
_NEW_ORTHO = {"ş": "sh", "ç": "ch", "ö": "o", "ğ": "g", "ı": "i", "ü": "u", "â": "a"}
_KEEP = set("abcdefghijklmnopqrstuvwxyz0123456789%$€₽")


def normalize(text: str) -> str:
    """For display/LLM copies: NFC, unified newlines, no invisible or bidi control characters."""
    t = unicodedata.normalize("NFC", text or "")
    t = t.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    return _INVISIBLE.sub("", t)


def _cyr_letter(text: str, i: int) -> str | None:
    ch = text[i]
    low = ch.lower()
    if low not in _CYR and low not in ("е", "ц", "ъ"):
        return None
    prev = text[i - 1].lower() if i > 0 else ""
    word_start = not prev.isalpha()
    if low == "е":
        out = "ye" if (word_start or prev in _VOWELS or prev in "ъь") else "e"
    elif low == "ц":
        out = "ts" if prev in _VOWELS else "s"
    elif low == "ъ":
        nxt = text[i + 1].lower() if i + 1 < len(text) else ""
        out = "" if nxt in _SOFT_BEFORE else "ʼ"
    else:
        out = _CYR[low]
    if ch != low and out:
        nxt = text[i + 1] if i + 1 < len(text) else ""
        prv = text[i - 1] if i > 0 else ""
        all_caps = (nxt.isalpha() and nxt.isupper()) or (not nxt.isalpha() and prv.isalpha() and prv.isupper())
        out = out.upper() if all_caps else out[0].upper() + out[1:]
    return out


def to_latin(text: str) -> str:
    parts = []
    for i, ch in enumerate(text):
        lat = _cyr_letter(text, i)
        parts.append(ch if lat is None else lat)
    return "".join(parts)


def has_cyrillic(text: str) -> bool:
    return any("Ѐ" <= c <= "ӿ" for c in text)


@dataclass
class Canon:
    text: str
    index: list[int]  # index[k] = position in the original text of canonical character k

    def span(self, start: int, end: int) -> tuple[int, int]:
        """Original-text span for canonical [start, end)."""
        if not self.index or start >= len(self.index):
            return (0, 0)
        end = max(start + 1, min(end, len(self.index)))
        return self.index[start], self.index[end - 1] + 1


def canon(text: str) -> Canon:
    out: list[str] = []
    idx: list[int] = []

    def emit(chars: str, pos: int) -> None:
        for c in chars:
            if c in _APOSTROPHES:
                continue
            c = _NEW_ORTHO.get(c, c)
            for d in c:
                if d == "İ":
                    d = "i"
                d = d.casefold()
                d = "".join(x for x in unicodedata.normalize("NFKD", d) if not unicodedata.combining(x))
                for e in d:
                    e = _NEW_ORTHO.get(e, e)
                    for f in e:
                        if f in _KEEP:
                            out.append(f)
                            idx.append(pos)
                        elif not out or out[-1] != " ":
                            out.append(" ")
                            idx.append(pos)

    text = text or ""
    for i, ch in enumerate(text):
        if ch in _APOSTROPHES:
            continue
        lat = _cyr_letter(text, i)
        emit(ch if lat is None else lat, i)

    # Join digit groups written with separators: "12 000 000" -> "12000000" (but not "1 5").
    s = "".join(out)
    keep = [True] * len(s)
    for m in re.finditer(r"(?<=\d) (?=\d{3}(?!\d))", s):
        keep[m.start()] = False
    joined = [c for c, k in zip(s, keep) if k]
    joined_idx = [p for p, k in zip(idx, keep) if k]
    # Trim
    start = 0
    while start < len(joined) and joined[start] == " ":
        start += 1
    end = len(joined)
    while end > start and joined[end - 1] == " ":
        end -= 1
    return Canon("".join(joined[start:end]), joined_idx[start:end])


def canon_text(text: str) -> str:
    return canon(text).text


# --- language statistics -------------------------------------------------------------------

_UZ_CYR_ONLY = set("ўқғҳ")
_RU_ONLY = set("ыэщ")
_UZ_LAT_MARKS = set("ʻʼ‘’'`şçöğ")
_UZ_STOP = {"va", "bu", "uchun", "bilan", "ham", "yoki", "emas", "bor", "yoq", "kerak", "boladi", "qilish",
            "qiling", "biz", "siz", "sizga", "yangi", "endi", "edi", "esa", "shu", "har", "eng", "kun", "yil",
            "gacha", "faqat", "hozir", "barcha", "orqali", "batafsil", "bepul", "narx", "narxi", "chegirma",
            "aksiya", "buyurtma", "sotuv", "mahsulot", "xizmat", "bizning", "sizning", "yana", "juda", "keyin"}
# Agglutinative endings that English or Russian Latin transliterations rarely have.
_UZ_SUFFIXES = ("lar", "lari", "larni", "larga", "ning", "dagi", "gacha", "imiz", "ingiz", "moqda", "yapti",
                "ishga", "adigan", "ilgan", "ganda", "ligi")
_UZ_CYR_STOP = {"ва", "бу", "учун", "билан", "ҳам", "ёки", "эмас", "бор", "йўқ", "керак", "бўлади", "сиз", "биз"}
_RU_STOP = {"и", "в", "на", "с", "для", "это", "по", "не", "что", "как", "из", "от", "до", "за", "при", "вы",
            "мы", "все", "или", "уже", "так", "только", "года", "году", "также"}
_EN_STOP = {"the", "and", "for", "with", "your", "you", "free", "now", "new", "get", "of", "to", "in", "is"}
_WORD = re.compile(r"[^\W\d_][^\W\d_ʻʼ‘’'`]*(?:[ʻʼ‘’'`][^\W\d_]+)*", re.UNICODE)


def language_stats(text: str) -> dict:
    """Shares of uz-latn / uz-cyrl / ru / en by word votes, plus the primary language."""
    votes = {"uz-latn": 0, "uz-cyrl": 0, "ru": 0, "en": 0}
    cyr_unknown = 0
    for w in _WORD.findall(text or ""):
        low = w.lower()
        if has_cyrillic(low):
            if set(low) & _UZ_CYR_ONLY or low in _UZ_CYR_STOP:
                votes["uz-cyrl"] += 1
            elif set(low) & _RU_ONLY or low in _RU_STOP:
                votes["ru"] += 1
            else:
                cyr_unknown += 1
        else:
            plain = canon_text(low).replace(" ", "")
            if (set(low) & _UZ_LAT_MARKS or plain in _UZ_STOP or (re.search(r"[qx]", low) and len(low) > 3)
                    or (len(plain) > 4 and plain.endswith(_UZ_SUFFIXES))):
                votes["uz-latn"] += 1
            elif low in _EN_STOP:
                votes["en"] += 1
    # Cyrillic words without a telling letter follow whichever Cyrillic language dominates.
    if cyr_unknown:
        target = "uz-cyrl" if votes["uz-cyrl"] > votes["ru"] else "ru"
        votes[target] += cyr_unknown
    total = sum(votes.values())
    if total == 0:
        return {"shares": {}, "primary": None, "words": 0, "has_state_language": False}
    shares = {k: round(v / total, 3) for k, v in votes.items() if v}
    primary = max(shares, key=shares.get)
    uz_share = shares.get("uz-latn", 0) + shares.get("uz-cyrl", 0)
    return {"shares": shares, "primary": primary, "words": total, "has_state_language": uz_share >= 0.2}
