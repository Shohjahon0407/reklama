"""Normalised keys shared by the registry parsers and the matcher: names, phones, domains, STIR,
licence numbers, dates and regions.

Everything works on what the official page or the post literally says; nothing is guessed (a
7-digit city number without its area code stays raw, an 11-digit typo is dropped).
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from yadro.extract.text import canon_text

# Same rules as the door (telegram_channels_door/parser/entities.py, normalize_phone); copied, because
# the core never imports door code. Uzbek mobile operator codes and landline area codes.
MOBILE_CODES = {"20", "33", "50", "55", "77", "88", "90", "91", "93", "94", "95", "97", "98", "99"}
AREA_CODES = {"61", "62", "65", "66", "67", "69", "70", "71", "72", "73", "74", "75", "76", "78", "79"}
PHONE_CODES = MOBILE_CODES | AREA_CODES
_SEP = r"[\s\-.]*"
PHONE_RE = re.compile(
    rf"(?<![\d+])(?:(?:\+\s*)?998{_SEP})?\(?\d{{2}}\)?{_SEP}\d{{3}}{_SEP}\d{{2}}{_SEP}\d{{2}}(?!\d)"
)
PREFIXED_PHONE_RE = re.compile(rf"(?<![\d+])\+?\s*998{_SEP}\(?\d{{2}}\)?{_SEP}\d{{3}}{_SEP}\d{{2}}{_SEP}\d{{2}}(?!\d)")
EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
FREE_MAIL = frozenset({
    "gmail.com", "googlemail.com", "mail.ru", "inbox.ru", "list.ru", "bk.ru", "yandex.ru", "yandex.com", "ya.ru",
    "rambler.ru", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "icloud.com", "proton.me",
    "protonmail.com", "mail.uz", "umail.uz",
})

# Legal forms and form-like descriptors, over canon_text() (Latin, lower case, no apostrophes);
# longer phrases first so "aksiyadorlik tijorat banki" goes before "aksiyadorlik".
_LEGAL_PHRASES = (
    r"chet el kapitali ishtirokidagi",
    r"xorijiy korxonasi?",
    r"qoshma korxonasi?",
    r"masuliyati ch[ae]klangan jamiyat(?:i)?(?: shaklidagi)?",
    r"(?:xususiy )?aksiyadorlik (?:innovatsiya |xususiy )?tijorat(?: ipoteka)?[ -]?banki",
    r"xususiy aksiyadorlik banki",
    r"aksiyadorlik (?:innovatsiya )?tijorat",
    r"aksiyadorlik jamiyati?",
    r"xususiy korxonasi?",
    r"davlat muassasasi",
    r"obshestvo s ogranichennoy otvetstvennostyu",
    r"aksionernoye obshestvo",
    r"limited liability company",
    r"joint stock company",
)
_LEGAL_ABBR = ("mchj", "xk", "qk", "aj", "at", "atb", "atib", "aitb", "xatb", "xab", "yatt", "mmt", "ooo", "zao",
               "oao", "ao", "ip", "llc", "ltd", "inc", "jsc")
_LEGAL_RE = re.compile(r"\b(?:" + "|".join(_LEGAL_PHRASES + _LEGAL_ABBR) + r")\b")
# Words that say what kind of business it is, not which one: a name made only of these ("Umra travel")
# identifies nobody and must not match a registry row by name.
GENERIC_NAME_TOKENS = frozenset({
    "umra", "umrah", "haj", "hajj", "ziyorat", "ziyorati", "travel", "tour", "tours", "turizm", "turizmi",
    "tourism", "xizmat", "xizmati", "xizmatlari", "service", "services", "servis", "group", "company",
    "kompaniya", "kompaniyasi", "jamiyat", "jamiyati", "bank", "banki", "lombard", "lombardi", "mikromoliya",
    "mikrokredit", "tashkiloti", "tashkilot", "mfo", "kredit", "credit", "finance", "finans", "moliya", "invest",
    "pay", "payment", "payments", "tolov", "crypto", "kripto", "exchange", "birja", "plus", "lux", "uz",
    "uzbekistan", "ozbekiston", "respublikasi", "markaz", "markazi", "center", "centre", "official", "rasmiy",
})

# Cyrillic letters that look exactly like Latin ones ("Сlick" in the payment register starts with a
# Cyrillic С); only replaced inside words that also contain Latin letters.
_LOOKALIKE = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X",
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j",
})
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)

_MONTHS = {"yanvar": 1, "fevral": 2, "mart": 3, "aprel": 4, "may": 5, "iyun": 6, "iyul": 7, "avgust": 8,
           "sentabr": 9, "sentyabr": 9, "oktabr": 10, "oktyabr": 10, "noyabr": 11, "dekabr": 12}
_EXCEL_EPOCH = date(1899, 12, 30)
_MIN_YEAR = 1950  # "08.01.1900" is a placeholder in the bank list, not a date

_REGIONS = (
    ("Qoraqalpog'iston Respublikasi", r"qoraqalpogiston|karakalpak\w*|nukus"),
    ("Andijon viloyati", r"andijon|andijan"),
    ("Buxoro viloyati", r"buxoro|bukhara"),
    ("Farg'ona viloyati", r"fargona|fergana|qoqon|kokand|margilon|margilan"),
    ("Jizzax viloyati", r"jizzax|jizzakh"),
    ("Xorazm viloyati", r"xorazm|khorezm|urganch|urgench"),
    ("Namangan viloyati", r"namangan"),
    ("Navoiy viloyati", r"navoiy|navoi"),
    ("Qashqadaryo viloyati", r"qashqadaryo|kashkadarya|qarshi|karshi"),
    ("Samarqand viloyati", r"samarqand|samarkand"),
    ("Sirdaryo viloyati", r"sirdaryo|syrdarya|guliston|gulistan"),
    ("Surxondaryo viloyati", r"surxondaryo|surkhandarya|termiz|termez"),
    ("Toshkent", r"toshkent|tashkent"),
)
# A region-centre name followed by "ko'chasi" etc. is a street ("A.Navoiy ko'chasi"), not a region.
_STREET_AFTER = r"(?! (?:\w+ )?(?:kochasi|kocha|kuchasi|shoh|shox|tor|berk|mfy|mavzesi|massivi|prospekti|street))"
_REGION_RE = re.compile(r"\b(?:" + "|".join(f"(?P<r{n}>{rx})" for n, (_, rx) in enumerate(_REGIONS)) + r")"
                        + _STREET_AFTER)
_TASHKENT_REGION = re.compile(r"^\W*(?:viloyat\w*|vil\b|region|oblast\w*)")


def collapse(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def fix_homoglyphs(text: str) -> str:
    def fix(m: re.Match) -> str:
        w = m.group(0)
        if re.search(r"[A-Za-z]", w) and re.search(r"[Ѐ-ӿ]", w):
            return w.translate(_LOOKALIKE)
        return w

    return _WORD.sub(fix, text or "")


def name_norm(name: str | None) -> str:
    """Latin, lower case, without quotes and legal forms (MChJ, AJ, OOO, LLC, ...)."""
    c = canon_text(fix_homoglyphs(name or ""))
    c = _LEGAL_RE.sub(" ", c)
    return re.sub(r"\s+", " ", c).strip()


def distinctive_tokens(norm: str) -> set[str]:
    return {t for t in norm.split() if t not in GENERIC_NAME_TOKENS}


def normalize_phone(raw: str | None) -> str | None:
    digits = re.sub(r"\D", "", raw or "")
    explicit = False
    if len(digits) == 12 and digits.startswith("998"):
        digits, explicit = digits[3:], True
    if len(digits) != 9:
        return None
    if not explicit and digits[:2] not in PHONE_CODES:
        return None
    return "+998" + digits


def phones_in(text: str | None, prefixed_only: bool = False) -> list[str]:
    """Phones written in a phone field (or, with prefixed_only, "+998 ..." numbers in free text)."""
    out: list[str] = []
    for m in (PREFIXED_PHONE_RE if prefixed_only else PHONE_RE).finditer(text or ""):
        p = normalize_phone(m.group(0))
        if p and p not in out:
            out.append(p)
    return out


def domain_norm(value: str | None) -> str | None:
    v = collapse(value).lower()
    if not v or v in ("-", "—"):
        return None
    v = re.sub(r"^[a-z][a-z0-9+.-]*://", "", v)
    v = re.split(r"[/?#\s]", v, maxsplit=1)[0].split("@")[-1].split(":")[0].strip(".")
    if v.startswith("www."):
        v = v[4:]
    return v if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", v) and re.search(r"\.[a-z]{2,}$", v) else None


def emails_in(text: str | None) -> list[str]:
    out: list[str] = []
    for m in EMAIL_RE.finditer(text or ""):
        e = m.group(0).lower()
        if e not in out:
            out.append(e)
    return out


def email_domain(email: str) -> str | None:
    d = domain_norm(email.rpartition("@")[2])
    return None if d is None or d in FREE_MAIL else d


def stir_norm(value: str | None) -> str | None:
    digits = re.sub(r"\D", "", value or "")
    return digits if len(digits) == 9 else None


def license_norm(value: str | None) -> str:
    v = collapse(value)
    if v in ("-", "—"):
        return ""
    return re.sub(r"[\s№#\-–—]", "", v).upper()


def license_key(value: str | None) -> str:
    """For comparison only: "CS #0021", "CS-21" and "cs0021" are the same licence."""
    return re.sub(r"\d+", lambda m: str(int(m.group(0))), license_norm(value))


def iso_date(value) -> str | None:
    """dd.mm.yyyy (with "y."/"й."/"г."), yyyy-mm-dd, Excel serial days, "2026-yil 14-oktabr"."""
    if value is None:
        return None
    s = collapse(str(value))
    if not s or s in ("-", "—"):
        return None
    found: date | None = None
    if m := re.search(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)", s):
        found = _date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    elif m := re.search(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)", s):
        found = _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    elif re.fullmatch(r"\d{5}(?:\.0+)?", s) and 20000 < float(s) < 80000:
        found = _EXCEL_EPOCH + timedelta(days=int(float(s)))
    elif m := re.search(r"(\d{4}) yil (\d{1,2}) (" + "|".join(_MONTHS) + r")", canon_text(s)):
        found = _date(int(m.group(1)), _MONTHS[m.group(3)], int(m.group(2)))
    if found is None or found.year < _MIN_YEAR:
        return None
    return found.isoformat()


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def region_of(address: str | None) -> str:
    """Viloyat (or Toshkent shahri / Qoraqalpog'iston) named first in the address; "" when none."""
    c = canon_text(fix_homoglyphs(address or ""))
    m = _REGION_RE.search(c)
    if not m:
        return ""
    n = int(next(k for k, v in m.groupdict().items() if v)[1:])
    name = _REGIONS[n][0]
    if name != "Toshkent":
        return name
    return "Toshkent viloyati" if _TASHKENT_REGION.match(c[m.end():]) else "Toshkent shahri"
