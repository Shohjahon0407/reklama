"""The official registries: where each one is published, how it is fetched and parsed into rows.

Every URL is either an entry page named here or a link found on a fetched page (menu, pagination,
file link): upload paths on cbu.uz carry random hashes and change with every update. Requests go out
with a generic User-Agent and at least settings.registries.min_interval_sec apart per host.
A list that cannot be read completely (a page failed, nothing parsed) raises FetchError and the
previous CSV stays: a partial list would turn real licensees into "not found".
"""

from __future__ import annotations

import hashlib
import html as htmlmod
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from rapidfuzz import fuzz
from selectolax.lexbor import LexborHTMLParser

from yadro.extract.text import canon_text
from yadro.registries.normalize import (collapse, email_domain, emails_in, iso_date, license_key, name_norm,
                                        phones_in, stir_norm)
from yadro.registries.store import make_row, raw_digest, read_meta, registry_paths, save_raw, write_registry
from yadro.registries.xlsx import XlsxError, read_xlsx

log = logging.getLogger(__name__)
PARSER_VERSION = "yadro-registries/1"
USER_AGENT = "Mozilla/5.0 (compatible; yadro-registry/0.1)"
MAX_BYTES = 30 * 1024 * 1024
MAX_PAGES = 60

UMRA_URL = ("https://gov.uz/oz/religions/pages/umra-tadbirlarini-tashkil-etish-va-otkazish-faoliyati-uchun-"
            "litsenziyaga-ega-bolgan-tadbirkorlik-subyektlari-royxati")
CBU_HOME = "https://cbu.uz/uz/"
NAPP_URL = "https://napp.uz/oz/pages/erlsp"
DEVELOPERS_TODO = (
    "PQ-4732 bo'yicha 'ulush kiritish asosida qurish uchun mablag'larni jalb etuvchi quruvchilarning elektron "
    "ro'yxati' ochiq ro'yxat (HTML/XLSX/CSV/API) sifatida topilmadi (2026-12-02). Nizom (lex.uz/docs/4831129, 2- va "
    "6-bandlar): ro'yxat Qurilish va uy-joy kommunal xo'jaligi vazirligi elektron platformasida yuritiladi, "
    "platforma havolasi berilmagan. Tekshirildi: lex.uz/docs/4831129 va 4831140; gov.uz/oz/mc ('Shaffof qurilish', "
    "'Qurilish sohasida litsenziyalash', 'Ijtimoiy ahamiyatga oid ma'lumotlar'); gov.uz/oz/nazoratmc ochiq "
    "ma'lumotlari; data.egov.uz qidiruvi (qurilish, ulush, quruvchi, uy-joy); reestr.uz (davlat axborot tizimlari "
    "reyestri, quruvchilar ro'yxati emas); raqobat.gov.uz va anhor.uz 2026-01-21 jarima xabarlari (ro'yxat havolasi "
    "yo'q); web qidiruv (o'zbek va rus tilida). Ro'yxat ochiq e'lon qilinmaguncha quruvchi reklamasi reyestr bo'yicha "
    "tekshirilmaydi: natija not_applicable (registry_unavailable), inspektor tekshiradi.")
# A list that suddenly lost more than half of its rows is more likely a changed page layout than a real
# change; the previous files stay unless the fetch is forced.
SHRINK_LIMIT = 0.5


class FetchError(Exception):
    pass


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Download:
    url: str
    final_url: str
    content: bytes
    content_type: str
    fetched_at: str
    encoding: str | None = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding or "utf-8", errors="replace")

    @property
    def extension(self) -> str:
        path = urlsplit(self.final_url).path.lower()
        m = re.search(r"\.(xlsx|xls|csv|pdf|json)$", path)
        if m:
            return m.group(1)
        return "html" if "html" in self.content_type.lower() or not self.content_type else "bin"


class Fetcher:
    """Polite HTTP GET with a record of everything downloaded (for the raw cache and raw_sha256)."""

    def __init__(self, timeout_sec: float, min_interval_sec: float, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.client = httpx.Client(timeout=timeout_sec, follow_redirects=True, transport=transport,
                                   headers={"User-Agent": USER_AGENT, "Accept-Language": "uz,ru;q=0.5,en;q=0.3"})
        self.min_interval = min_interval_sec
        self._sleep = sleep
        self._clock = clock
        self._last: dict[str, float] = {}
        self._cache: dict[str, Download] = {}
        self.downloads: list[Download] = []
        self.requests = 0

    def get(self, url: str, cache: bool = False) -> Download:
        if cache and url in self._cache:
            self.downloads.append(self._cache[url])
            return self._cache[url]
        host = urlsplit(url).hostname or ""
        wait = self._last.get(host, float("-inf")) + self.min_interval - self._clock()
        if wait > 0:
            self._sleep(wait)
        try:
            r = self.client.get(url)
        finally:
            self._last[host] = self._clock()
            self.requests += 1
        if r.status_code != 200:
            raise FetchError(f"{url}: HTTP {r.status_code}")
        if len(r.content) > MAX_BYTES:
            raise FetchError(f"{url}: {len(r.content)} bytes, larger than {MAX_BYTES}")
        dl = Download(url, str(r.url), r.content, r.headers.get("content-type", ""), utc_iso(), r.encoding)
        self.downloads.append(dl)
        if cache:
            self._cache[url] = dl
        return dl

    def close(self) -> None:
        self.client.close()


@dataclass
class Fetched:
    rows: list[dict]
    source_url: str  # the list (page or file) actually used
    source_page: str  # entry page
    notes: list[str] = field(default_factory=list)
    as_of: str | None = None  # the date the source itself states, if any
    todo: str | None = None


@dataclass(frozen=True)
class Source:
    name: str
    title: str
    services: tuple[str, ...]
    publisher: str
    entry_url: str
    fetch: Callable[[Fetcher], Fetched]


# --- html helpers -------------------------------------------------------------------------------

def _clean(text: str | None) -> str:
    """Visible text; some cbu.uz values hold escaped markup ("<p align=...>") that must go too."""
    return collapse(re.sub(r"<[^>]+>", " ", htmlmod.unescape(text or "")))


def _node_text(node, sep: str = " ") -> str:
    return _clean(node.text(deep=True, separator=sep, strip=False)) if node is not None else ""


def anchors(html: str, base_url: str) -> list[tuple[str, str]]:
    """(absolute href, link text) of every link on the page."""
    out = []
    for a in LexborHTMLParser(html).css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        out.append((urljoin(base_url, href), _node_text(a)))
    return out


def file_link(html: str, base_url: str, ext: str, label_rx: str) -> str | None:
    for url, text in anchors(html, base_url):
        if urlsplit(url).path.lower().endswith(ext) and re.search(label_rx, canon_text(text)):
            return url
    return None


def page_links(html: str, base_url: str, param: str = "PAGEN_1") -> dict[int, str]:
    """{page number: url} from the pagination links of a Bitrix list."""
    out: dict[int, str] = {}
    for url, _ in anchors(html, base_url):
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        number = next((v for k, v in query if k == param), None)
        if not number or not number.isdigit():
            continue
        # The site's page cache carries tracking parameters (utm_source=...); they do not change the list.
        query = [(k, v) for k, v in query if not k.lower().startswith("utm_")]
        out.setdefault(int(number), urlunsplit(parts._replace(query=urlencode(query))))
    return out


def _label(text: str) -> str:
    c = canon_text(text)
    for key, rx in (("address", r"manzil|adres|address"), ("license", r"litsenz|licen"),
                    ("inn", r"^(?:inn|stir|tin)\b"), ("helpline", r"ishonch telefon"),
                    ("phone", r"telefon|phone"), ("email", r"e ?mail|pochta"), ("website", r"veb|sayt|site")):
        if re.search(rx, c):
            return key
    return c


def _fields(items) -> dict[str, str]:
    """<li><strong>Label:</strong><span>value</span></li> pairs; "-" means empty."""
    out: dict[str, str] = {}
    for li in items:
        strong = li.css_first("strong")
        if strong is None:
            continue
        span = li.css_first("span")
        value = _node_text(span) if span is not None else _clean(_node_text(li).replace(_node_text(strong), "", 1))
        out.setdefault(_label(_node_text(strong)), "" if value in ("-", "—") else value)
    return out


def _split_license(value: str | None) -> tuple[str, str | None]:
    """"22, 15.02.2020" / "156, -" / "172, 2026-yil 14-oktabr" -> (number, ISO date or None)."""
    number, _, rest = (value or "").partition(",")
    return number.strip(), iso_date(rest)


# --- umra (gov.uz) ------------------------------------------------------------------------------

BRANCH_HEADINGS = {"filiallar", "filiallari", "filiali"}


def _child_divs(node) -> list:
    return [c for c in node.iter(include_text=False) if c.tag == "div"]


def _lines(fragment: str) -> list[str]:
    """Text lines of a fragment: <br> and block ends break lines; inline tags are dropped without a
    separator (one phone is split over a <span> on the umra page)."""
    parts = re.split(r"<br\s*/?>|</div>|</p>|</li>", fragment, flags=re.IGNORECASE)
    return [t for t in (collapse(htmlmod.unescape(re.sub(r"<[^>]+>", "", p))) for p in parts) if t]


def parse_umra(html: str) -> tuple[list[dict], str | None]:
    """Rows of the Religious Affairs Committee licensee page and its "Oxirgi yangilanish" stamp.

    The list is CMS markup without tables: a card is a <div> with two child <div>s, a number badge and a
    content box ("“Name” MChJ", "Manzil:"/"Asosiy manzil:", "Telefon:", optional "Filiallar" lines)."""
    tree = LexborHTMLParser(html)
    for s in tree.css("script, style"):
        s.decompose()
    root = tree.css_first('#main-content [class*="body_body__"]') or tree.body
    main = tree.css_first("#main-content") or tree.body
    m = re.search(r"\b(20\d\d-\d\d-\d\d \d\d:\d\d:\d\d)\b", _node_text(main))
    rows = []
    for card in root.css("div") if root is not None else []:
        kids = _child_divs(card)
        if len(kids) != 2 or not re.fullmatch(r"\d{1,3}", _node_text(kids[0])):
            continue
        box = kids[1]
        while len(_child_divs(box)) == 1 and not _clean(box.text(deep=False)):
            box = _child_divs(box)[0]
        parts = _child_divs(box)
        if parts:
            rows.append(_umra_row(int(_node_text(kids[0])), parts))
    rows.sort(key=lambda r: r[0])
    return [r for _, r in rows], m.group(1) if m else None


def _umra_row(number: int, parts: list) -> tuple[int, dict]:
    name = _node_text(parts[0])
    fields: dict[str, str] = {}
    branch_lines: list[str] = []
    in_branches = False
    for p in parts[1:]:
        lines = _lines(p.html or "")
        if not lines:
            continue
        if in_branches:
            branch_lines += lines
            continue
        heads = [i for i, line in enumerate(lines) if canon_text(line) in BRANCH_HEADINGS]
        if heads:
            in_branches = True
            branch_lines += lines[heads[0] + 1:]
            continue
        strong = p.css_first("strong")
        if strong is None:
            fields.setdefault("other", " ".join(lines))
            continue
        label = _node_text(strong)
        fields.setdefault(_label(label), _clean(" ".join(lines)).removeprefix(label).strip())
    branches = []
    for line in branch_lines:
        phones = phones_in(line, prefixed_only=True)
        address = re.sub(r"\+\s*998[\d\s\-().]*", " ", line)
        address = collapse(re.sub(r"[—–]", " ", address)).strip(" ,;")
        branches.append({"address": address, "phones": phones, "raw": line})
    row = make_row(name_raw=name, phones=phones_in(fields.get("phone"), prefixed_only=True),
                   address=fields.get("address"), status="active",
                   extra={"number": number, "phones_raw": fields.get("phone"), "branches": branches,
                          "other": fields.get("other")})
    return number, row


def fetch_umra(f: Fetcher) -> Fetched:
    dl = f.get(UMRA_URL)
    if "NEXT_HTTP_ERROR_FALLBACK;404" in dl.text:
        raise FetchError(f"{dl.final_url}: gov.uz sahifani topmadi (soft 404)")
    rows, updated = parse_umra(dl.text)
    if not rows:
        raise FetchError(f"{dl.final_url}: ro'yxatdan birorta yozuv o'qilmadi")
    branches = sum(len(json_list(r, "branches")) for r in rows)
    return Fetched(rows, dl.final_url, UMRA_URL, as_of=updated,
                   notes=[f"sahifada 'Oxirgi yangilanish': {updated or '-'}", f"filiallar: {branches}",
                          "sahifada STIR, litsenziya raqami va muddati yo'q: moslik telefon va nom bo'yicha"])


def json_list(row: dict, key: str) -> list:
    value = json.loads(row.get("extra") or "{}").get(key)
    return value if isinstance(value, list) else []


# --- Central Bank (cbu.uz) ----------------------------------------------------------------------

def cbu_page(f: Fetcher, path: str, label_rx: str) -> str:
    """A register page reached from the cbu.uz/uz/ menu (by its path or its menu text)."""
    home = f.get(CBU_HOME, cache=True)
    by_text = None
    for url, text in anchors(home.text, home.final_url):
        parts = urlsplit(url)
        if not (parts.hostname or "").endswith("cbu.uz"):
            continue
        if parts.path.rstrip("/").endswith(path):
            return url
        if by_text is None and re.fullmatch(label_rx, canon_text(text)):
            by_text = url
    if by_text:
        return by_text
    raise FetchError(f"{CBU_HOME}: menyuda {path} sahifasiga havola topilmadi")


def parse_cbu_bank_cards(html: str, base_url: str) -> list[dict]:
    out = []
    for a in LexborHTMLParser(html).css("div.filter_container a.structure"):
        fields = _fields(a.css("ul.structure__contact li"))
        out.append({"name": _node_text(a.css_first(".structure__title")),
                    "category": _node_text(a.css_first(".structure__meta")),
                    "href": urljoin(base_url, a.attributes.get("href") or ""), **fields})
    return out


def parse_cbu_bank_detail(html: str) -> dict:
    tree = LexborHTMLParser(html)
    return _fields(tree.css("ul.bcard__contact li"))


def _xlsx_header(rows: list[list[str]], wanted: dict[str, str]) -> tuple[int, dict[str, int]]:
    """Header row index and {field: column}, found by canonical keywords (column order may change)."""
    for i, row in enumerate(rows):
        cells = [canon_text(c) for c in row]
        cols: dict[str, int] = {}
        for key, rx in wanted.items():
            j = next((j for j, c in enumerate(cells) if c and re.search(rx, c) and j not in cols.values()), None)
            if j is not None:
                cols[key] = j
        if len(cols) == len(wanted):
            return i, cols
    raise FetchError(f"xlsx: sarlavha qatori topilmadi ({', '.join(wanted)})")


def _cell(row: list[str], cols: dict[str, int], key: str) -> str:
    j = cols.get(key)
    v = collapse(row[j]) if j is not None and j < len(row) else ""
    return "" if v in ("-", "—") else v


def _data_rows(rows: list[list[str]], start: int) -> list[tuple[int, list[str]]]:
    """Rows numbered "1", "2." ... in the first column, with their spreadsheet row number."""
    return [(n + 1, r) for n, r in enumerate(rows) if n > start and r and re.fullmatch(r"\d+\.?", collapse(r[0]))]


def parse_cbu_banks_xlsx(data: bytes) -> list[dict]:
    _, rows = read_xlsx(data)
    head, cols = _xlsx_header(rows, {"short": r"qisqartma nomi", "license": r"litsenziya raqami",
                                     "name": r"^bank nomi", "stir": r"^stir$|^inn$", "website": r"veb ?sayt"})
    out = []
    for n, r in _data_rows(rows, head):
        lic = _cell(r, cols, "license")
        if not lic:
            continue  # the Central Bank itself
        out.append({"short": _cell(r, cols, "short"), "license": lic, "name": _cell(r, cols, "name"),
                    "stir": _cell(r, cols, "stir"), "website": _cell(r, cols, "website"), "xlsx_row": n})
    return out


def _same_bank(card_name: str, x: dict) -> bool:
    a = name_norm(card_name)
    return bool(a) and any(b and fuzz.partial_ratio(a, b) >= 80 for b in (name_norm(x.get("name")),
                                                                          name_norm(x.get("short"))))


def _xlsx_bank(card: dict, number: str, by_license: dict[str, dict], xlsx: list[dict]) -> dict:
    """The XLSX row of a bank card. The XLSX lags behind the HTML list and some of its licence numbers are
    stale, so a licence join counts only when the names agree; otherwise one clear name match is used."""
    x = by_license.get(license_key(number))
    if x and _same_bank(card["name"], x):
        return x
    a = name_norm(card["name"])
    hits = [y for y in xlsx if a and fuzz.token_set_ratio(a, name_norm(y.get("name"))) >= 95]
    return hits[0] if len(hits) == 1 else {}


def bank_rows(cards: list[dict], details: dict[str, dict], xlsx: list[dict]) -> list[dict]:
    by_license = {license_key(x["license"]): x for x in xlsx}
    rows = []
    for c in cards:
        number, ldate = _split_license(c.get("license"))
        d = details.get(c["href"], {})
        x = _xlsx_bank(c, number, by_license, xlsx)
        stir_x, stir_d = stir_norm(x.get("stir")), stir_norm(d.get("inn"))
        phones_raw = [v for v in (d.get("phone"), d.get("helpline")) if v]
        emails = emails_in(d.get("email"))
        extra = {"category": c.get("category"), "license_date": ldate, "page": c["href"],
                 "aliases": [x["short"]] if x.get("short") else [], "phones_raw": phones_raw, "emails": emails,
                 "stir_source": "xlsx" if stir_x else ("detail_page" if stir_d else None),
                 "inn_detail_page": stir_d if stir_d and stir_x and stir_d != stir_x else None,
                 "xlsx_name": x.get("name") if x.get("name") and x.get("name") != c["name"] else None,
                 "xlsx_license": x.get("license") if x and license_key(x.get("license")) != license_key(number)
                 else None}
        rows.append(make_row(
            name_raw=c["name"], stir=stir_x or stir_d, license_no=number,
            phones=[p for raw in phones_raw for p in phones_in(raw)],
            domains=[c.get("website"), d.get("website"), x.get("website")] + [email_domain(e) for e in emails],
            address=c.get("address") or d.get("address"), status="active", extra=extra))
    return rows


def fetch_banks(f: Fetcher) -> Fetched:
    url = cbu_page(f, "/credit-organizations/banks/head-offices", r"tijorat banklarining bosh ofislari")
    page = f.get(url)
    cards = parse_cbu_bank_cards(page.text, page.final_url)
    if not cards:
        raise FetchError(f"{page.final_url}: banklar ro'yxati o'qilmadi")
    details, missing = {}, []
    for c in cards:
        try:
            details[c["href"]] = parse_cbu_bank_detail(f.get(c["href"]).text)
        except (FetchError, httpx.HTTPError) as e:
            missing.append(f"{c['href']} ({e})")
    notes = [f"{len(cards)} ta bank, {len(details)} ta bank sahifasi o'qildi"]
    if missing:
        notes.append(f"{len(missing)} ta bank sahifasi olinmadi (STIR/telefon yo'q): " + "; ".join(missing[:5]))
    xlsx: list[dict] = []
    xlsx_url = file_link(page.text, page.final_url, ".xlsx", r"bosh ofis|bank")
    if xlsx_url:
        try:
            xlsx = parse_cbu_banks_xlsx(f.get(xlsx_url).content)
            notes.append(f"STIR va qisqa nomlar XLSX dan (litsenziya raqami bo'yicha): {xlsx_url}")
        except (FetchError, XlsxError, httpx.HTTPError) as e:
            notes.append(f"XLSX o'qilmadi: {e}")
    return Fetched(bank_rows(cards, details, xlsx), page.final_url, CBU_HOME, notes=notes)


def parse_cbu_departments(html: str, base_url: str) -> list[dict]:
    """Cards of the microcredit and pawnshop lists (name, Manzil, Litsenziya raqami, INN)."""
    out = []
    for a in LexborHTMLParser(html).css("div.filter_container a.department"):
        out.append({"name": _node_text(a.css_first(".department__name")),
                    "href": urljoin(base_url, a.attributes.get("href") or ""),
                    **_fields(a.css(".department__info"))})
    return out


def department_rows(cards: list[dict]) -> list[dict]:
    rows, seen = [], set()
    for c in cards:
        if c["href"] in seen:
            continue
        seen.add(c["href"])
        number, ldate = _split_license(c.get("license"))
        rows.append(make_row(name_raw=c["name"], stir=c.get("inn"), license_no=number, address=c.get("address"),
                             status="active", extra={"license_date": ldate, "page": c["href"],
                                                     "inn_raw": c.get("inn") or None}))
    return rows


def fetch_pages(f: Fetcher, first_url: str, parse: Callable[[str, str], list[dict]]) -> tuple[list[dict], list[str]]:
    """Every page of a paginated list, following the page links found on the pages themselves."""
    first = f.get(first_url)
    cards = parse(first.text, first.final_url)
    pending = page_links(first.text, first.final_url)
    done, pages = {1}, [first.final_url]
    while todo := sorted(n for n in pending if n not in done):
        if len(done) >= MAX_PAGES:
            raise FetchError(f"{first_url}: {MAX_PAGES} dan ortiq sahifa")
        dl = f.get(pending[todo[0]])
        done.add(todo[0])
        pages.append(dl.final_url)
        cards += parse(dl.text, dl.final_url)
        for k, v in page_links(dl.text, dl.final_url).items():
            pending.setdefault(k, v)
    return cards, pages


def _fetch_departments(f: Fetcher, path: str, label_rx: str) -> Fetched:
    url = cbu_page(f, path, label_rx)
    cards, pages = fetch_pages(f, url, parse_cbu_departments)
    rows = department_rows(cards)
    if not rows:
        raise FetchError(f"{url}: ro'yxatdan birorta yozuv o'qilmadi")
    return Fetched(rows, url, CBU_HOME, notes=[f"{len(pages)} sahifa, {len(rows)} ta tashkilot"])


def fetch_microfinance(f: Fetcher) -> Fetched:
    return _fetch_departments(f, "/credit-organizations/microcredit", r"mikromoliya tashkilotlari")


def fetch_pawnshops(f: Fetcher) -> Fetched:
    return _fetch_departments(f, "/credit-organizations/pawn-shops", r"lombardlar")


def parse_payment_orgs_xlsx(data: bytes) -> tuple[list[dict], str]:
    sheet, rows = read_xlsx(data)
    head, cols = _xlsx_header(rows, {"name": r"tolov tashkiloti nomi", "brand": r"tovar belgisi",
                                     "date": r"litsenziya berilgan sana", "license": r"litsenziya raqami",
                                     "address": r"manzil", "website": r"veb ?sayt|sayt"})
    out = []
    for n, r in _data_rows(rows, head):
        brand = _cell(r, cols, "brand")
        out.append(make_row(name_raw=_cell(r, cols, "name"), license_no=_cell(r, cols, "license"),
                            domains=[_cell(r, cols, "website")], address=_cell(r, cols, "address"), status="active",
                            extra={"brand": brand or None, "aliases": [b.strip() for b in brand.split(",") if b.strip()],
                                   "license_date": iso_date(_cell(r, cols, "date")), "xlsx_row": n}))
    return out, sheet


def parse_e_money_xlsx(data: bytes) -> list[dict]:
    _, rows = read_xlsx(data)
    head, cols = _xlsx_header(rows, {"system": r"elektron pullar tizimi nomi", "operator": r"operator nomi",
                                     "issuer": r"emitent nomi", "start": r"boshlangan sana"})
    out = []
    for n, r in _data_rows(rows, head):
        operator = _cell(r, cols, "operator")
        out.append(make_row(name_raw=_cell(r, cols, "system"), status="active",
                            extra={"operator": operator, "aliases": [operator] if operator else [],
                                   "issuer": _cell(r, cols, "issuer"), "start_date": iso_date(_cell(r, cols, "start")),
                                   "xlsx_row": n}))
    return out


def parse_payment_operators_xlsx(data: bytes) -> tuple[list[dict], str | None]:
    _, rows = read_xlsx(data)
    as_of = next((iso_date(c) for r in rows for c in r if "holatiga" in canon_text(c)), None)
    head, cols = _xlsx_header(rows, {"operator": r"operator nomi", "system": r"tolov tizimi nomi",
                                     "date": r"litsenziya berilgan sana", "renewed": r"yangilangan sana",
                                     "license": r"litsenziya raqami", "address": r"manzil",
                                     "website": r"veb ?sayt|sayt"})
    out = []
    for n, r in _data_rows(rows, head):
        system = _cell(r, cols, "system")
        out.append(make_row(name_raw=_cell(r, cols, "operator"), license_no=_cell(r, cols, "license"),
                            domains=[_cell(r, cols, "website")], address=_cell(r, cols, "address"), status="active",
                            extra={"payment_system": system, "aliases": [system] if system else [],
                                   "license_date": iso_date(_cell(r, cols, "date")),
                                   "license_renewed": iso_date(_cell(r, cols, "renewed")), "xlsx_row": n}))
    return out, as_of


def _payment_file(f: Fetcher, page_path: str, page_rx: str, file_rx: str) -> tuple[Download, str]:
    page_url = cbu_page(f, page_path, page_rx)
    page = f.get(page_url, cache=True)
    url = file_link(page.text, page.final_url, ".xlsx", file_rx)
    if not url:
        raise FetchError(f"{page.final_url}: reyestr XLSX havolasi topilmadi")
    return f.get(url), page.final_url


def fetch_payment_orgs(f: Fetcher) -> Fetched:
    dl, page = _payment_file(f, "/payment-systems/registers/payment-organizations", r"tolov tashkilotlari",
                             r"tolov tashkilot")
    rows, sheet = parse_payment_orgs_xlsx(dl.content)
    if not rows:
        raise FetchError(f"{dl.final_url}: XLSX dan birorta yozuv o'qilmadi")
    return Fetched(rows, dl.final_url, page, notes=[f"XLSX varag'i: {sheet}"])


def fetch_e_money(f: Fetcher) -> Fetched:
    dl, page = _payment_file(f, "/payment-systems/registers/payment-organizations", r"tolov tashkilotlari",
                             r"elektron pul")
    rows = parse_e_money_xlsx(dl.content)
    if not rows:
        raise FetchError(f"{dl.final_url}: XLSX dan birorta yozuv o'qilmadi")
    return Fetched(rows, dl.final_url, page, notes=["litsenziya raqami yo'q: tizim va operator nomi bo'yicha"])


def fetch_payment_operators(f: Fetcher) -> Fetched:
    dl, page = _payment_file(f, "/payment-systems/registers/operators-of-payment-systems",
                             r"tolov tizimlari operatorlari", r"operator")
    rows, as_of = parse_payment_operators_xlsx(dl.content)
    if not rows:
        raise FetchError(f"{dl.final_url}: XLSX dan birorta yozuv o'qilmadi")
    return Fetched(rows, dl.final_url, page, as_of=as_of, notes=[f"XLSX holati: {as_of or '-'}"])


# --- crypto-asset service providers (napp.uz) --------------------------------------------------

_CRYPTO_LICENSE = re.compile(r"\b(AA|CE|CD|CS)\s*[#№]?\s*(\d{3,4})\b")
_CRYPTO_TYPES = (("kripto birja", "crypto_exchange"), ("kripto depozitariy", "crypto_depository"),
                 ("kripto dokon", "crypto_store"), ("kripto magazin", "crypto_store"), ("mayning", "mining_pool"))
_NUMBER_WORDS = {"bir": 1, "ikki": 2, "uch": 3, "tort": 4, "besh": 5, "olti": 6, "yetti": 7, "sakkiz": 8,
                 "toqqiz": 9, "on": 10, "on ikki": 12}
_SUSPENDED = re.compile(r"(\d{4}) yil (\d{1,2}) (yanvar|fevral|mart|aprel|may|iyun|iyul|avgust|sentabr|oktabr|"
                        r"noyabr|dekabr)\w* (\d+|on ikki|[a-z]+) oy\w* toxtatib turil")


def _crypto_status(grounds: str, active_table: bool) -> tuple[str, dict]:
    c = canon_text(grounds)
    if not active_table:
        return ("terminated" if re.search(r"bekor qilin|tugatil|annul", c) else "expired"), {}
    if re.search(r"toxtatib turil", c) and not re.search(r"qayta tiklan|tiklandi", c):
        info: dict = {}
        if m := _SUSPENDED.search(c):
            months = int(m.group(4)) if m.group(4).isdigit() else _NUMBER_WORDS.get(m.group(4))
            start = iso_date(f"{m.group(1)}-yil {m.group(2)}-{m.group(3)}")
            info = {"suspended_from": start, "suspended_months": months}
            if start and months:
                y, mo = int(start[:4]), int(start[5:7]) + months
                info["suspended_until"] = f"{y + (mo - 1) // 12:04d}-{(mo - 1) % 12 + 1:02d}-{start[8:]}"
        return "suspended", info
    return "active", {}


def _entity_block(td) -> dict:
    """Name, legal form, address, emails and phones from the first column of a register row."""
    text = _node_text(td)
    head, found, rest = text.partition("Manzil:")
    name_raw = collapse(head).strip(" .,") if found else ""
    if not name_raw:
        strong = next((s for s in td.css("strong") if "@" not in _node_text(s)), None)
        name_raw = _node_text(strong)
    address = re.split(r"\b(?:Email|E-mail|Telefon|Tel\.?)\s*:", rest, maxsplit=1)[0].strip(" .,")
    phones = []
    for m in re.finditer(r"Telefon\s*:\s*([^A-Za-z]*)", text):
        phones += phones_in(m.group(1))
    stir = None
    if m := re.search(r"\b(?:STIR|INN|ИНН)\b\D{0,5}(\d{3}\s?\d{3}\s?\d{3})\b", text):
        stir = m.group(1)
    return {"name_raw": name_raw, "address": address, "emails": emails_in(text), "phones": phones, "stir": stir}


def _tables_with_state(info) -> list[tuple[object, bool]]:
    """(table, is_active_table): the inactive register follows a heading "Amal qilmayotgan ..."."""
    out, last_text = [], ""
    for node in info.iter(include_text=False):
        tables = [node] if node.tag == "table" else node.css("table")
        if tables:
            for t in tables:
                out.append((t, "amal qilmayotgan" not in canon_text(last_text)))
            continue
        text = _node_text(node)
        if text:
            last_text = text
    return out


def parse_napp_erlsp(html: str, base_url: str) -> list[dict]:
    tree = LexborHTMLParser(html)
    info = tree.css_first("div.info-p") or tree.body
    rows = []
    for table, active in _tables_with_state(info):
        kind = None
        for tr in table.css("tr"):
            tds = tr.css("td")
            text = canon_text(_node_text(tr))
            if len(tds) == 1 or (len(tds) < 5 and tds and tds[0].attributes.get("colspan")):
                kind = next((k for label, k in _CRYPTO_TYPES if label in text), kind)
                continue
            if len(tds) < 6 or text.startswith("t r") or not re.search(r"\d", _node_text(tds[0])):
                continue
            ent = _entity_block(tds[1])
            m = _CRYPTO_LICENSE.search(_node_text(tds[3]).replace("–", "-"))
            if not m or not ent["name_raw"]:
                continue
            grounds = _node_text(tds[5])
            status, susp = _crypto_status(grounds, active)
            link = tds[6].css_first("a[href]") if len(tds) > 6 else None
            pdf = quote(urljoin(base_url, link.attributes.get("href") or ""), safe=":/?#[]@!$&'()*+,;=%") \
                if link is not None else None
            rows.append(make_row(
                name_raw=ent["name_raw"], stir=ent["stir"], license_no=f"{m.group(1)}{m.group(2)}",
                phones=ent["phones"], domains=[email_domain(e) for e in ent["emails"]], address=ent["address"],
                status=status,
                extra={"license_display": f"{m.group(1)} #{m.group(2)}", "license_type": kind,
                       "license_date": iso_date(_node_text(tds[4])), "grounds": grounds, "emails": ent["emails"],
                       "founders": _node_text(tds[2]), "license_pdf": pdf,
                       "register_table": "active" if active else "inactive", **susp}))
    return rows


def fetch_crypto(f: Fetcher) -> Fetched:
    dl = f.get(NAPP_URL)
    rows = parse_napp_erlsp(dl.text, dl.final_url)
    if not rows:
        raise FetchError(f"{dl.final_url}: reyestr jadvalidan birorta yozuv o'qilmadi")
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return Fetched(rows, dl.final_url, NAPP_URL,
                   notes=["holatlar: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())),
                          "domenlar litsenziatning elektron pochtasidan (veb-sayt ustuni yo'q)"])


def fetch_developers(f: Fetcher) -> Fetched:
    return Fetched([], "", "", todo=DEVELOPERS_TODO)


SOURCES: dict[str, Source] = {s.name: s for s in (
    Source("umra_operators", "“Umra” tadbirlarini tashkil etish va o'tkazish litsenziyasiga ega tadbirkorlik "
           "subyektlari", ("umra",), "gov.uz (Din ishlari bo'yicha qo'mita)", UMRA_URL, fetch_umra),
    Source("banks", "Tijorat banklarining bosh ofislari", ("bank",), "cbu.uz (Markaziy bank)", CBU_HOME, fetch_banks),
    Source("microfinance", "Mikromoliya tashkilotlari", ("mfo",), "cbu.uz (Markaziy bank)", CBU_HOME,
           fetch_microfinance),
    Source("pawnshops", "Lombardlar", ("lombard",), "cbu.uz (Markaziy bank)", CBU_HOME, fetch_pawnshops),
    Source("payment_orgs", "To'lov tashkilotlarining reyestri", ("payment",), "cbu.uz (Markaziy bank)", CBU_HOME,
           fetch_payment_orgs),
    Source("e_money_systems", "Elektron pullar tizimlari reyestri", ("payment",), "cbu.uz (Markaziy bank)", CBU_HOME,
           fetch_e_money),
    Source("payment_system_operators", "To'lov tizimlari operatorlarining reyestri", ("payment",),
           "cbu.uz (Markaziy bank)", CBU_HOME, fetch_payment_operators),
    Source("crypto_providers", "Kripto-aktivlar aylanmasi sohasidagi xizmat provayderlari litsenziyalari "
           "elektron reyestri", ("crypto",), "napp.uz (Istiqbolli loyihalar milliy agentligi)", NAPP_URL,
           fetch_crypto),
    Source("developers", "Ulush kiritish asosida quruvchilarning elektron ro'yxati (PQ-4732)", ("developer",), "-",
           "", fetch_developers),
)}


# --- fetch + store -----------------------------------------------------------------------------

@dataclass
class FetchReport:
    name: str
    status: str  # ok, todo, failed
    rows: int = 0
    source_url: str = ""
    fetched_at: str | None = None
    message: str = ""
    notes: list[str] = field(default_factory=list)


def fetch_registries(settings, names: list[str], fetcher: Fetcher | None = None,
                     now: datetime | None = None, force: bool = False) -> list[FetchReport]:
    """Fetches, parses and stores each registry; a failed one keeps its previous files."""
    own = fetcher is None
    f = fetcher or Fetcher(settings.registries.timeout_sec, settings.registries.min_interval_sec)
    try:
        return [_fetch_one(settings, SOURCES[name], f, now, force) for name in names]
    finally:
        if own:
            f.close()


def _fetch_one(settings, src: Source, f: Fetcher, now: datetime | None, force: bool = False) -> FetchReport:
    f.downloads = []
    try:
        res = src.fetch(f)
    except (FetchError, XlsxError, httpx.HTTPError) as e:
        log.error("registry %s: %s", src.name, e)
        return FetchReport(src.name, "failed", message=f"{type(e).__name__}: {e}")
    at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    fetched_at = at.isoformat(timespec="seconds")
    files = []
    if f.downloads:
        files = save_raw(settings.core_data_dir / "registry_cache", src.name, f.downloads,
                         at.strftime("%Y%m%dT%H%M%SZ"))
    before = read_meta(registry_paths(settings.knowledge_dir, src.name)[1]).get("row_count")
    if not force and isinstance(before, int) and before > 0 and len(res.rows) < before * SHRINK_LIMIT:
        message = (f"{len(res.rows)} qator o'qildi, oldingi ro'yxatda {before}: sahifa tuzilishi o'zgargan "
                   "bo'lishi mumkin; yuklanganlari registry_cache da, majburlash uchun --force")
        log.error("registry %s: %s", src.name, message)
        return FetchReport(src.name, "failed", len(res.rows), res.source_url, fetched_at, message, res.notes)
    meta = {"title": src.title, "source_url": res.source_url, "source_page": res.source_page,
            "fetched_at": fetched_at, "raw_sha256": raw_digest(files), "parser": PARSER_VERSION, "todo": res.todo,
            "notes": res.notes or None, "publisher": src.publisher, "services": list(src.services),
            "as_of": res.as_of, "raw_files": files}
    write_registry(settings.knowledge_dir, src.name, res.rows, meta)
    log.info("registry %s: %d rows from %s", src.name, len(res.rows), res.source_url or "-")
    return FetchReport(src.name, "todo" if res.todo else "ok", len(res.rows), res.source_url, fetched_at,
                       res.todo or "", res.notes)
