"""Is the advertiser in the official registry for the service it advertises?

Keys are tried in order: STIR (exact) -> licence number -> domain or phone (branch phones too) -> name
(rapidfuzz over name_norm: the best of ratio, token_sort_ratio and the ratio of the names without spaces).
token_set_ratio is deliberately not used: it scores 100 when a short generic name is contained in a longer
one ("Umra Travel" in "Hikmat Umra Travel"), and a false match would clear an advertiser that an inspector
should look at. One Check per registry of the service:
  match           a key found one organisation with a valid licence (key_type + confidence)
  expired         it was found, but its licence is past license_valid_until or expired/terminated/suspended
  ambiguous       the key fits several organisations equally well
  no_match        the list was searched and nothing fitted. This is never a conclusion that the
                  advertiser has no licence (names are written differently, lists lag behind): the
                  wording is always "rasmiy ro'yxatda topilmadi" and an inspector has to look
  not_applicable  the service needs no registry check, or its list is empty/not available
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from rapidfuzz import fuzz

from yadro.config import RegistrySettings
from yadro.registries.load import Registry, Row
from yadro.registries.normalize import (distinctive_tokens, domain_norm, email_domain, license_key, license_norm,
                                        name_norm, normalize_phone, stir_norm)

SERVICES = ("umra", "bank", "mfo", "lombard", "payment", "developer", "crypto", "medical", "education", "none")
SERVICE_REGISTRIES = {
    "umra": ("umra_operators",),
    "bank": ("banks",),
    "mfo": ("microfinance",),
    "lombard": ("pawnshops",),
    "payment": ("payment_orgs", "e_money_systems", "payment_system_operators"),
    "developer": ("developers",),
    "crypto": ("crypto_providers",),
}
SERVICE_LABELS = {"umra": "umra", "bank": "bank", "mfo": "mikromoliya", "lombard": "lombard",
                  "payment": "to'lov xizmati", "developer": "quruvchi", "crypto": "kripto", "medical": "tibbiy xizmat",
                  "education": "ta'lim xizmati", "none": "-"}
NOT_FOUND = "rasmiy ro'yxatda topilmadi"
KEY_LABELS = {"stir": "STIR", "license_no": "litsenziya raqami", "domain": "domen", "phone": "telefon", "name": "nom"}
STATUS_LABELS = {"expired": "muddati o'tgan", "terminated": "bekor qilingan", "suspended": "to'xtatib turilgan",
                 "unknown": "noma'lum", "active": "amal qiladi"}
STRONG_KEYS = ("stir", "license_no")
# Platforms, not advertisers: never a registry key.
PLATFORM_DOMAINS = {"t.me", "telegram.me", "telegram.dog", "instagram.com", "facebook.com", "fb.com", "youtube.com",
                    "youtu.be", "tiktok.com", "google.com", "play.google.com", "apps.apple.com", "wa.me",
                    "whatsapp.com", "x.com", "twitter.com", "vk.com", "ok.ru", "bit.ly", "linktr.ee"}
LICENSE_RE = re.compile(
    r"(?:litsenziya\w*|лицензи\w*|licen[cs]e\w*|guvohnoma\w*)\s*(?:raqami|номер|number)?\s*[:\-]?\s*"
    r"(?:№|N[oº°]?\.?|#)?\s*([A-ZА-Я]{0,4}[\s\-]?#?\s*\d[\d\-/]*[A-ZА-Я0-9]*)",
    re.IGNORECASE,
)
# A number counts only with a marker somewhere in the mention ("№", "#", "raqami", ":", "No"):
# "litsenziya bor 2024-yildan" names no licence.
_LICENSE_MARK = re.compile(r"[№#:]|\b(?:raqami|номер|nomer|number)\b|\bN[oº°]?\.?(?=\s*\d)", re.IGNORECASE)
_UNLICENSED = re.compile(r"\b(?:litsenziyasiz|лицензиясиз)\w*", re.IGNORECASE)


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def license_numbers(text: str | None) -> list[str]:
    return [m.group(1) for m in LICENSE_RE.finditer(text or "") if _LICENSE_MARK.search(m.group(0))]


def scrub(text: str | None) -> str | None:
    """Model-written text must not call anyone unlicensed: a registry miss is not proof of that."""
    if not text:
        return text
    return _UNLICENSED.sub("litsenziyasi rasmiy ro'yxatda topilmagan", text)


@dataclass
class Subject:
    service: str
    advertiser_name: str | None = None
    stirs: list[str] = field(default_factory=list)
    license_nos: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    tg_usernames: list[str] = field(default_factory=list)
    license_text: str | None = None


def _add(values: list[str], value: str | None) -> None:
    if value and value not in values:
        values.append(value)


def make_subject(service: str | None, advertiser_name: str | None = None, *, stirs=(), license_nos=(), phones=(),
                 domains=(), urls=(), tg_usernames=(), license_text: str | None = None) -> Subject:
    """Normalised keys; licence numbers written in license_text are added to license_nos."""
    s = Subject(service if service in SERVICES else "none", (advertiser_name or "").strip() or None,
                license_text=license_text)
    for v in stirs:
        _add(s.stirs, stir_norm(v))
    for v in list(license_nos) + license_numbers(license_text):
        _add(s.license_nos, license_norm(v) or None)
    for v in phones:
        _add(s.phones, normalize_phone(v))
    for v in list(domains) + list(urls):
        d = domain_norm(v)
        if d and d not in PLATFORM_DOMAINS and not any(d.endswith("." + p) for p in PLATFORM_DOMAINS):
            _add(s.domains, d)
    for v in tg_usernames:
        _add(s.tg_usernames, (v or "").strip().lower().lstrip("@") or None)
    return s


def subject_from_item(item, service: str | None, advertiser_name: str | None, license_text: str | None) -> Subject:
    """Keys from the door's entities (stir, license_no, phone, domain, url, button_url, email, tg_username);
    an e-mail on the advertiser's own domain counts as that domain (free mail services do not)."""
    by_type: dict[str, list[str]] = {}
    for e in item.entities:
        by_type.setdefault(e.type, []).append(e.value)
    mail_domains = [d for d in (email_domain(v) for v in by_type.get("email", [])) if d]
    return make_subject(service, advertiser_name, stirs=by_type.get("stir", []),
                        license_nos=by_type.get("license_no", []), phones=by_type.get("phone", []),
                        domains=by_type.get("domain", []) + mail_domains,
                        urls=by_type.get("url", []) + by_type.get("button_url", []),
                        tg_usernames=by_type.get("tg_username", []), license_text=license_text)


@dataclass
class Check:
    service: str
    registry: str  # "-" when the service has no registry at all
    result: str  # match, no_match, ambiguous, not_applicable, expired
    needs_review: bool
    key_type: str | None = None
    key_value: str | None = None
    confidence: float | None = None
    method: str | None = None  # exact, branch, fuzzy
    score: float | None = None
    row: Row | None = None
    details: dict = field(default_factory=dict)
    advertiser_name: str | None = None
    publisher: str = ""
    fetched_at: str | None = None
    sha256: str | None = None
    source_url: str = ""

    @property
    def matched(self) -> bool:
        return self.result in ("match", "expired")

    @property
    def entity_type(self) -> str:
        if self.key_type:
            return "company_name" if self.key_type == "name" else self.key_type
        if self.advertiser_name:
            return "company_name"
        tried = self.details.get("keys_tried") or []
        return tried[0] if tried else "service"

    @property
    def entity_value(self) -> str:
        if self.key_value:
            return self.key_value
        if self.advertiser_name:
            return self.advertiser_name
        values = self.details.get("key_values") or {}
        tried = self.details.get("keys_tried") or []
        return (values.get(tried[0]) or "") if tried else self.service

    def columns(self) -> dict:
        """registry_checks columns: the v3 ones and the legacy ones older readers use."""
        details = dict(self.details)
        if self.row is not None:
            details.setdefault("company_name", self.row.name_raw)
        if self.source_url:
            details.setdefault("source_url", self.source_url)
        return {
            "entity_type": self.entity_type, "entity_value": self.entity_value, "registry_name": self.registry,
            "matched": self.matched, "match_method": self.method, "score": self.score, "match_details": details,
            "result": self.result, "key_type": self.key_type, "confidence": self.confidence,
            "needs_review": self.needs_review, "service": self.service,
            "matched_row": self.row.stored() if self.row is not None else None,
            "registry_fetched_at": self.fetched_at, "registry_sha256": self.sha256,
        }

    def _head(self) -> str:
        when = f", {self.fetched_at[:10]} holatiga" if self.fetched_at else ""
        return f"Reyestr tekshiruvi ({self.registry}, {self.publisher or '-'}{when})"

    def _key(self) -> str:
        return f"{KEY_LABELS.get(self.key_type or '', self.key_type)} {self.key_value!r}"

    def fact(self) -> str:
        """One line for the legal model (Uzbek)."""
        reason = self.details.get("reason")
        if self.result == "not_applicable":
            if reason == "service_none":
                return ("Reyestr tekshiruvi: reklama qilingan xizmat litsenziya reyestri bo'yicha tekshiriladigan "
                        "xizmat sifatida aniqlanmadi; reyestr tekshirilmadi.")
            if reason == "no_registry_for_service":
                return (f"Reyestr tekshiruvi: {SERVICE_LABELS.get(self.service, self.service)} uchun reyestr "
                        "ulanmagan; tekshirilmadi.")
            todo = f" ({self.details['todo']})" if self.details.get("todo") else ""
            return (f"{self._head()}: ro'yxat mavjud emas yoki bo'sh{todo}; tekshirib bo'lmadi, inspektor "
                    "tekshiradi.")
        name = self.row.name_raw if self.row is not None else ""
        if self.result == "match":
            lic = f"; litsenziya {self.row.license_no}" if self.row is not None and self.row.license_no else ""
            text = f"{self._head()}: {self._key()} bo'yicha topildi: {name}{lic} (ishonch {self.confidence:.2f})."
            if reason == "strong_key_not_found":
                text += (" Lekin postdagi " + ", ".join(KEY_LABELS[k] for k in self.details.get("not_found", []))
                         + " ro'yxatdagi yozuvga mos emas; inspektor tekshiradi.")
            return text
        if self.result == "expired":
            status = STATUS_LABELS.get(self.details.get("status") or "", self.details.get("status") or "")
            until = self.row.license_valid_until if self.row is not None else ""
            when = f", amal qilish muddati {until}" if until else ""
            return (f"{self._head()}: {self._key()} bo'yicha topildi: {name}, lekin litsenziya amal qilmaydi "
                    f"(holati: {status}{when}); inspektor tekshiradi.")
        if self.result == "ambiguous":
            names = "; ".join(c["name_raw"] for c in self.details.get("candidates", [])[:4])
            return (f"{self._head()}: {self._key()} bir nechta yozuvga mos keldi ({names}); aniq emas, inspektor "
                    "tekshiradi.")
        tried = ", ".join(KEY_LABELS[k] for k in self.details.get("keys_tried", [])) or "taqqoslanadigan kalit yo'q"
        who = f"reklama beruvchi {self.advertiser_name!r}" if self.advertiser_name else "reklama beruvchi"
        hint = ""
        if self.details.get("candidate"):
            c = self.details["candidate"]
            hint = f"; nomi o'xshash yozuv: {c['name_raw']} ({c['score']:.0f}/100, moslik uchun yetarli emas)"
        return (f"{self._head()}: {who} {NOT_FOUND} (tekshirilgan kalitlar: {tried}{hint}). Bu litsenziya "
                "yo'qligini anglatmaydi: nom boshqacha yozilgan yoki ro'yxat yangilanmagan bo'lishi mumkin; "
                "inspektor tekshiradi.")

    def reason(self) -> str | None:
        """Short Uzbek review reason, or None when nothing needs a person."""
        if not self.needs_review:
            return None
        label = SERVICE_LABELS.get(self.service, self.service)
        if self.result == "no_match":
            return f"{label}: {NOT_FOUND}"
        if self.result == "ambiguous":
            return f"{label}: reyestrda bir nechta mos yozuv"
        if self.result == "expired":
            status = STATUS_LABELS.get(self.details.get("status") or "", "amal qilmaydi")
            return f"{label}: litsenziya amal qilmaydi ({status})"
        if self.result == "not_applicable":
            return f"{label}: reyestr mavjud emas, tekshirilmadi ({self.registry})"
        if self.details.get("reason") == "strong_key_not_found":
            return f"{label}: STIR/litsenziya raqami ro'yxatdagi yozuvga mos emas"
        return f"{label}: reyestr natijasini tekshirish kerak"


def check_subject(registries: dict[str, Registry], subject: Subject, cfg: RegistrySettings,
                  today: date | None = None) -> list[Check]:
    today = today or utc_today()
    service = subject.service
    if service == "none":
        return [Check(service, "-", "not_applicable", False, details={"reason": "service_none"},
                      advertiser_name=subject.advertiser_name)]
    names = list(SERVICE_REGISTRIES.get(service, ()))
    names += [n for n, r in registries.items() if n not in names and service in r.services]
    if not names:
        return [Check(service, "-", "not_applicable", False, details={"reason": "no_registry_for_service"},
                      advertiser_name=subject.advertiser_name)]
    checks = []
    for name in names:
        reg = registries.get(name)
        if reg is None or not reg.usable_for(service):
            checks.append(_unavailable(name, service, reg, subject))
        else:
            checks.append(_check(reg, service, subject, cfg, today))
    _cover(checks)
    return checks


def _unavailable(name: str, service: str, reg: Registry | None, subject: Subject) -> Check:
    details = {"reason": "registry_unavailable"}
    if reg is not None and reg.todo:
        details["todo"] = reg.todo
    return Check(service, name, "not_applicable", True, details=details, advertiser_name=subject.advertiser_name,
                 publisher=reg.publisher if reg else "", fetched_at=reg.fetched_at if reg else None,
                 sha256=reg.sha256 if reg else None, source_url=reg.source_url if reg else "")


def _cover(checks: list[Check]) -> None:
    """One registry of a service found the advertiser: misses in its other registries need no review
    (a payment organisation is not also an e-money system)."""
    hit = next((c for c in checks if c.result == "match"), None)
    if hit is None:
        return
    for c in checks:
        if c is not hit and c.result in ("no_match", "not_applicable") and c.needs_review:
            c.needs_review = False
            c.details["covered_by"] = hit.registry


def _checkable(rows: list[Row]) -> dict[str, bool]:
    return {"stir": any(r.stir for r in rows), "license_no": any(r.license_no for r in rows),
            "domain": any(r.domains for r in rows), "phone": any(r.phones or r.branch_phones for r in rows),
            "name": any(r.variants for r in rows)}


def _check(reg: Registry, service: str, subject: Subject, cfg: RegistrySettings, today: date) -> Check:
    rows = reg.rows_for(service)
    can = _checkable(rows)
    base = {"advertiser_name": subject.advertiser_name, "publisher": reg.publisher, "fetched_at": reg.fetched_at,
            "sha256": reg.sha256, "source_url": reg.source_url}
    tried: list[str] = []
    values: dict[str, str] = {}
    not_found: list[str] = []

    def note(key: str, value: str) -> None:
        if key not in tried:
            tried.append(key)
        values.setdefault(key, value)

    for key, wanted in (("stir", subject.stirs), ("license_no", subject.license_nos)):
        if not can[key]:
            continue
        for v in wanted:
            note(key, v)
            hits = [r for r in rows if (r.stir == v if key == "stir" else license_key(r.license_no) == license_key(v))]
            if hits:
                return _decide(reg, service, key, v, hits, 1.0, "exact", today, base, tried, values, not_found)
        if wanted:
            not_found.append(key)
    if can["domain"]:
        for d in subject.domains:
            note("domain", d)
            hits = [r for r in rows if any(d == x or d.endswith("." + x) for x in r.domains)]
            if hits:
                return _decide(reg, service, "domain", d, hits, 0.9, "exact", today, base, tried, values, not_found)
    if can["phone"]:
        for p in subject.phones:
            note("phone", p)
            hits = [r for r in rows if p in r.phones]
            method = "exact"
            if not hits:
                hits, method = [r for r in rows if p in r.branch_phones], "branch"
            if hits:
                return _decide(reg, service, "phone", p, hits, 0.9, method, today, base, tried, values, not_found)
    details: dict = {}
    if subject.advertiser_name and can["name"]:
        note("name", subject.advertiser_name)
        scored, partial = _name_scores(rows, subject.advertiser_name, cfg)
        if scored and scored[0][0] >= cfg.name_match:
            top = scored[0][0]
            close = [r for s, r in scored if s >= top - cfg.ambiguous_margin]
            hits = [r for s, r in scored if r.entity == scored[0][1].entity and s >= cfg.name_match]
            if len({r.entity for r in close}) > 1:
                return _ambiguous(reg, service, "name", subject.advertiser_name, close, base, tried, values,
                                  method="fuzzy", score=top, scores=[s for s, _ in scored])
            return _decide(reg, service, "name", subject.advertiser_name, hits, round(top / 100, 4),
                           "exact" if top >= 100 else "fuzzy", today, base, tried, values, not_found, score=top)
        if len({r.entity for _, r in partial}) > 1:
            # the advertiser's name is only part of several registered names: a person has to pick
            return _ambiguous(reg, service, "name", subject.advertiser_name, [r for _, r in partial], base, tried,
                              values, method="partial", score=partial[0][0], scores=[s for s, _ in partial])
        if scored:
            details["candidate"] = {"name_raw": scored[0][1].name_raw, "score": round(scored[0][0], 1)}
        elif partial:
            details["candidate"] = {"name_raw": partial[0][1].name_raw, "score": round(partial[0][0], 1),
                                    "partial_name": True}
        elif not distinctive_tokens(name_norm(subject.advertiser_name)):
            details["name_too_generic"] = True
    return Check(service, reg.name, "no_match", True, score=details.get("candidate", {}).get("score"),
                 details={"reason": "not_found", "keys_tried": tried, "key_values": values, **details}, **base)


def name_similarity(a: str, b: str) -> float:
    """0-100 for two normalised names; extra or missing words lower the score."""
    if a == b:
        return 100.0
    compact_a, compact_b = a.replace(" ", ""), b.replace(" ", "")
    if compact_a and compact_a == compact_b:
        return 100.0
    return float(max(fuzz.ratio(a, b), fuzz.token_sort_ratio(a, b), fuzz.ratio(compact_a, compact_b)))


def _name_scores(rows: list[Row], name: str,
                 cfg: RegistrySettings) -> tuple[list[tuple[float, Row]], list[tuple[float, Row]]]:
    """(rows scoring >= name_candidate, rows whose name merely contains the advertiser's name).
    A contained name is never a match on its own: it only makes the check ambiguous or a candidate."""
    q = name_norm(name)
    if not distinctive_tokens(q):
        return [], []
    scored, partial = [], []
    for r in rows:
        best = max((name_similarity(q, v) for v in r.variants), default=0.0)
        if best >= cfg.name_candidate:
            scored.append((float(best), r))
        elif any(fuzz.token_set_ratio(q, v) >= 100 for v in r.variants):
            partial.append((float(best), r))
    scored.sort(key=lambda x: -x[0])
    partial.sort(key=lambda x: -x[0])
    return scored, partial


def _decide(reg, service, key, value, hits: list[Row], confidence, method, today, base, tried, values, not_found,
            score: float | None = None) -> Check:
    if len({r.entity for r in hits}) > 1:
        return _ambiguous(reg, service, key, value, hits, base, tried, values, method=method, score=score)
    details = {"keys_tried": tried, "key_values": values}
    active = [r for r in hits if r.active_on(today)]
    if active:
        row = active[0]
        needs_review = False
        if not_found:
            # A STIR/licence number written in the post belongs to no listed organisation, yet another
            # key found this one: someone has to look.
            details.update(reason="strong_key_not_found", not_found=not_found)
            needs_review = True
        return Check(service, reg.name, "match", needs_review, key, value, confidence, method,
                     score if score is not None else 100.0, row, details, **base)
    row = max(hits, key=lambda r: (r.license_valid_until, r.extra.get("license_date") or ""))
    status = row.status if row.status in ("expired", "terminated", "suspended") else "expired"
    details.update(reason="license_inactive", status=status)
    return Check(service, reg.name, "expired", True, key, value, confidence, method,
                 score if score is not None else 100.0, row, details, **base)


def _ambiguous(reg, service, key, value, rows: list[Row], base, tried, values, method, score=None,
               scores=None) -> Check:
    seen, cands = set(), []
    for r in rows:
        if r.entity not in seen:
            seen.add(r.entity)
            cands.append({"name_raw": r.name_raw, "stir": r.stir, "license_no": r.license_no, "status": r.status})
    details = {"reason": "several_rows", "candidates": cands[:10], "keys_tried": tried, "key_values": values}
    if scores:
        details["scores"] = [round(s, 1) for s in scores[:10]]
    return Check(service, reg.name, "ambiguous", True, key, value, None, method, score, None, details, **base)


def strong_evidence(checks: list[Check]) -> bool:
    """A STIR or licence number from the post that the list does not hold, or that leads to an inactive
    licence. A name that was not found is weak evidence: it may simply be written differently."""
    for c in checks:
        if c.result == "no_match" and set(STRONG_KEYS) & set(c.details.get("keys_tried") or []):
            return True
        if c.result == "expired" and c.key_type in STRONG_KEYS:
            return True
    return False


def umra_signal(checks: list[Check]) -> str | None:
    """Only a handful of operators hold an umra licence: an umra ad that fits none of them is a strong
    signal (risk at least high, a person reviews it). Still not a verdict."""
    for c in checks:
        if c.service == "umra" and c.registry == "umra_operators" and c.result == "no_match":
            return f"umra: {NOT_FOUND}"
    return None


def review_reasons(checks: list[Check]) -> list[str]:
    return list(dict.fromkeys(r for r in (c.reason() for c in checks) if r))
