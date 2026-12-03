"""Pulls "who" signals out of a post: links, phones, usernames, tax ids...

Only records what is literally in the post. Deciding who the advertiser is belongs to the core.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, parse_qsl, urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser

from parser.parse import ParsedPost
from parser.textutil import clean_inline

CONTEXT_CHARS = 50

# Uzbek mobile operator codes and landline area codes (first two digits after +998).
MOBILE_CODES = {"20", "33", "50", "55", "77", "88", "90", "91", "93", "94", "95", "97", "98", "99"}
AREA_CODES = {"61", "62", "65", "66", "67", "69", "70", "71", "72", "73", "74", "75", "76", "78", "79"}
PHONE_CODES = MOBILE_CODES | AREA_CODES

TELEGRAM_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
# Paths under t.me that are not usernames.
TG_RESERVED = {"s", "c", "joinchat", "addstickers", "addemoji", "share", "proxy", "socks", "iv", "login", "addlist", "boost", "contact", "setlanguage", "bg", "invoice", "giftcode", "m"}

_SEP = r"[\s\-.]*"
PHONE_RE = re.compile(
    rf"(?<![\d+])(?:(?:\+\s*)?998{_SEP})?\(?\d{{2}}\)?{_SEP}\d{{3}}{_SEP}\d{{2}}{_SEP}\d{{2}}(?!\d)"
)
CARD_RE = re.compile(r"(?<!\d)(?:\d{4}[\s\-]?){3}\d{4}(?!\d)")
EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'«»“”]+", re.IGNORECASE)
_TLDS = "uz|com|ru|net|org|io|me|app|info|biz|pro|shop|store|online|site|xyz|kz|tj|kg|co|tv|ai|dev|link|click|top|club|live|cc|su|рф"
BARE_DOMAIN_RE = re.compile(
    rf"(?<![\w@./-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:{_TLDS})(?![\w-])(?:/[^\s<>\"'«»“”]*)?",
    re.IGNORECASE,
)
TG_USERNAME_RE = re.compile(r"(?<![\w@./])@([A-Za-z][A-Za-z0-9_]{3,31})(?![\w])")
HASHTAG_RE = re.compile(r"(?<![\w#&/])#(\w*[^\W\d_]\w*)")
STIR_RE = re.compile(r"(?<![\d\w])\d{9}(?![\d\w])")
STIR_KEYWORD_RE = re.compile(r"(STIR|СТИР|INN|ИНН|TIN)\W{0,5}$", re.IGNORECASE)
MONEY_AFTER_RE = re.compile(r"^\s*(so['ʻ‘’`]?m|сум|sum|uzs|\$|usd|dollar|рубл|руб)", re.IGNORECASE)
LICENSE_RE = re.compile(
    r"(?:litsenziya\w*|лицензи\w*|licen[cs]e|guvohnoma\w*)\s*(?:raqami|номер|number)?\s*[:\-]?\s*"
    r"(?:№|N[oº°]?\.?|#)?\s*([A-ZА-Я]{0,4}[\s\-]?\d[\d\-/]*[A-ZА-Я0-9]*)",
    re.IGNORECASE,
)
_TRAILING = ".,;:!?)]}»”\"'…"
REF_PARAMS = frozenset({"ref", "rid", "tag", "site", "aff", "affid", "aff_id", "affiliate", "refid", "ref_id",
                        "referral", "promo", "promocode", "invite", "invite_code"})
PROMO_RE = re.compile(
    r"(?:promo\s?kod|promokod|pramokod|промокод|промо\s?код|promo\s?code|kupon\s?kodi|купон\s?код\w*|kod\s*:)"
    r"\s*[:\-–—.=]?\s*([A-Za-z0-9][A-Za-z0-9_\-]{2,23})\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FoundEntity:
    type: str
    value: str
    raw: str
    context: str | None = None


class _Collector:
    def __init__(self, text: str):
        self.text = text
        self.items: list[FoundEntity] = []
        self._seen: set[tuple[str, str]] = set()

    def add(self, type_: str, value: str, raw: str, context: str | None = None, span=None) -> None:
        key = (type_, value)
        if not value or key in self._seen:
            return
        self._seen.add(key)
        if context is None and span is not None:
            context = self.context(*span)
        self.items.append(FoundEntity(type_, value, raw, context))

    def context(self, start: int, end: int) -> str:
        a, b = max(0, start - CONTEXT_CHARS), min(len(self.text), end + CONTEXT_CHARS)
        return re.sub(r"\s+", " ", self.text[a:b]).strip()

    def context_of(self, needle: str) -> str | None:
        if needle:
            i = self.text.find(needle)
            if i >= 0:
                return self.context(i, i + len(needle))
        return None


def extract_entities(post: ParsedPost) -> list[FoundEntity]:
    c = _Collector(post.text)
    extract_from_text(post.text, c)

    for href, anchor in _anchors(post.text_html):
        _add_url(c, href, raw=anchor or href, context=c.context_of(anchor) or anchor)

    for b in post.buttons:
        if b.get("url"):
            url = _normalize_url(b["url"])
            c.add("button_url", url, raw=b.get("text") or b["url"], context=b.get("text"))
            _add_url(c, b["url"], raw=b.get("text") or b["url"], context=b.get("text"), as_url=False)

    lp = post.link_preview
    if lp and lp.get("url"):
        ctx = " | ".join(x for x in (lp.get("site_name"), lp.get("title")) if x) or None
        _add_url(c, lp["url"], raw=lp["url"], context=ctx)

    if post.forwarded_from_url:
        _add_url(c, post.forwarded_from_url, raw=post.forwarded_from or post.forwarded_from_url,
                 context=f"forwarded from {post.forwarded_from or post.forwarded_from_url}")
    source = forward_source(post.forwarded_from_url, post.forwarded_from)
    if source:
        c.add("forward_source", source, post.forwarded_from or post.forwarded_from_url,
              context=f"forwarded from {post.forwarded_from or source}")

    for m in post.media:
        name = m.meta.get("file_name") if m.type == "document" else None
        if name:
            c.add("file_name", re.sub(r"\s+", " ", name).strip(), name, context=m.meta.get("size_text"))
    return c.items


def forward_source(url: str | None, name: str | None) -> str | None:
    """Channel a post was forwarded from: the username in t.me/<name>/<id>, else the shown name.
    The username keeps its case as Telegram wrote it; graph code compares it case-insensitively."""
    if url:
        parts = urlsplit(_normalize_url(url))
        host = (parts.hostname or "").lower().removeprefix("www.")
        segs = [x for x in parts.path.split("/") if x]
        if host in TELEGRAM_HOSTS and segs and segs[0].lower() not in TG_RESERVED and not segs[0].startswith("+"):
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", segs[0]):
                return segs[0]
    name = (name or "").strip()
    return name or None


def extract_from_text(text: str, c: _Collector | None = None) -> list[FoundEntity]:
    c = c or _Collector(text)
    taken: list[tuple[int, int]] = []

    def free(span) -> bool:
        return all(span[1] <= a or span[0] >= b for a, b in taken)

    for m in CARD_RE.finditer(text):
        taken.append(m.span())

    for m in EMAIL_RE.finditer(text):
        taken.append(m.span())
        c.add("email", m.group(0).lower(), m.group(0), span=m.span())

    for m in URL_RE.finditer(text):
        raw = m.group(0).rstrip(_TRAILING)
        span = (m.start(), m.start() + len(raw))
        taken.append(span)
        _add_url(c, raw, raw=raw, span=span)

    for m in BARE_DOMAIN_RE.finditer(text):
        raw = m.group(0).rstrip(_TRAILING)
        span = (m.start(), m.start() + len(raw))
        if not free(span):
            continue
        taken.append(span)
        # A bare "brand.uz" is a domain mention; only with a path is it a concrete link.
        _add_url(c, raw, raw=raw, span=span, as_url="/" in raw)

    for m in TG_USERNAME_RE.finditer(text):
        if free(m.span()):
            c.add("tg_username", "@" + m.group(1).lower(), m.group(0), span=m.span())

    for m in HASHTAG_RE.finditer(text):
        if free(m.span()):
            c.add("hashtag", "#" + m.group(1).lower(), m.group(0), span=m.span())

    for m in PROMO_RE.finditer(text):
        token = m.group(1)
        # Promo codes are written in capitals or carry digits; "promokod bilan" is not a code.
        if not (any(ch.isdigit() for ch in token) or token.isupper()):
            continue
        c.add("promo_code", token.upper(), m.group(0).strip(), span=m.span())

    for m in LICENSE_RE.finditer(text):
        if free(m.span(1)):
            taken.append(m.span(1))
            value = re.sub(r"\s+", "", m.group(1)).upper()
            c.add("license_no", value, m.group(0).strip(), span=m.span())

    stir_spans = []
    for m in STIR_RE.finditer(text):
        if not free(m.span()):
            continue
        before = text[max(0, m.start() - 25):m.start()]
        after = text[m.end():m.end() + 12]
        if STIR_KEYWORD_RE.search(before):
            stir_spans.append(m)
        elif m.group(0)[:2] in PHONE_CODES:
            continue  # unformatted phone; picked up below
        elif not MONEY_AFTER_RE.search(after):
            stir_spans.append(m)
    for m in stir_spans:
        taken.append(m.span())
        c.add("stir", m.group(0), m.group(0), span=m.span())

    for m in PHONE_RE.finditer(text):
        if not free(m.span()):
            continue
        phone = normalize_phone(m.group(0))
        if phone:
            taken.append(m.span())
            c.add("phone", phone, m.group(0).strip(), span=m.span())
    return c.items


def normalize_phone(raw: str) -> str | None:
    digits = re.sub(r"\D", "", raw)
    explicit = False
    if len(digits) == 12 and digits.startswith("998"):
        digits, explicit = digits[3:], True
    if len(digits) != 9:
        return None
    if not explicit and digits[:2] not in PHONE_CODES:
        return None
    return "+998" + digits


def _add_url(c: _Collector, href: str, raw: str, context: str | None = None, span=None,
             as_url: bool = True) -> None:
    href = href.strip()
    low = href.lower()
    if low.startswith("mailto:"):
        email = href[7:].split("?")[0]
        c.add("email", email.lower(), raw, context=context, span=span)
        return
    if low.startswith("tel:"):
        phone = normalize_phone(href[4:])
        if phone:
            c.add("phone", phone, raw, context=context, span=span)
        return
    if low.startswith("tg://"):
        q = parse_qs(urlsplit(href).query)
        domain = (q.get("domain") or [None])[0]
        c.add("tg_link", href, raw, context=context, span=span)
        if domain:
            c.add("tg_username", "@" + domain.lower(), raw, context=context, span=span)
        return
    url = _normalize_url(href)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        return
    bare_host = host[4:] if host.startswith("www.") else host
    if bare_host in TELEGRAM_HOSTS:
        c.add("tg_link", url, raw, context=context, span=span)
        username = _tg_username_from_path(parts.path)
        if username:
            c.add("tg_username", "@" + username, raw, context=context, span=span)
        return
    if as_url:
        c.add("url", url, raw, context=context, span=span)
    c.add("domain", bare_host, raw, context=context, span=span)
    params = {k.lower(): v for k, v in parse_qsl(parts.query, keep_blank_values=False)}
    if REF_PARAMS & params.keys():
        c.add("ref_link", url, raw, context=context, span=span)
        aff = affiliate_id(bare_host, params)
        if aff:
            c.add("affiliate_id", aff, raw, context=context, span=span)


def affiliate_id(host: str, params: dict[str, str]) -> str | None:
    """Stable id of an affiliate link: "<programme>:<id>".

    Affiliate programmes rotate their domains (refpa749456.pro, refpa27918.com, refpa-78460.com ...)
    while the partner id stays (tag=s_1342963m_355c_), so the programme is the domain family without
    its number and the id comes from the query, never from the domain.
    """
    labels = host.split(".")
    base = labels[-2] if len(labels) >= 2 else labels[0]
    programme = re.sub(r"[-_]?\d+$", "", base) or base
    tag = params.get("tag")
    if tag:
        m = re.match(r"^([a-z]+_\d+)", tag.lower())
        return f"{programme}:{m.group(1) if m else tag.lower()}"
    for key in ("ref", "rid", "aff", "affid", "aff_id", "affiliate", "refid", "ref_id", "referral", "promo",
                "promocode", "invite", "invite_code", "site"):
        value = (params.get(key) or "").strip()
        if value:
            return f"{programme}:{value.lower()}"
    return None


def _normalize_url(href: str) -> str:
    href = href.strip().rstrip(_TRAILING)
    for _ in range(3):  # Telegram sometimes escapes twice: "&amp;amp;site=" inside href
        if "&amp;" not in href:
            break
        href = html.unescape(href)
    if not re.match(r"^[a-z][a-z0-9+.-]*://", href, re.IGNORECASE):
        href = "https://" + href
    parts = urlsplit(href)
    path = "" if parts.path == "/" else parts.path
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, parts.fragment))


def _tg_username_from_path(path: str) -> str | None:
    seg = path.strip("/").split("/")[0] if path else ""
    if not seg or seg.lower() in TG_RESERVED or seg.startswith("+"):
        return None
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", seg):
        return seg.lower()
    return None


def _anchors(text_html: str | None) -> list[tuple[str, str]]:
    if not text_html:
        return []
    tree = LexborHTMLParser(f"<div>{text_html}</div>")
    out = []
    for a in tree.css("a[href]"):
        out.append((a.attributes["href"], clean_inline(a) or ""))
    return out
