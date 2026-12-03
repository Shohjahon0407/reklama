"""Request helpers shared by the HTML pages and the JSON API: settings, the read-only reader and
query-string filters (same names in both, so a filtered page URL maps 1:1 to an API URL)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from typing import Iterator

from fastapi import Query, Request

from panel.data.db import Reader
from panel.schemas import ItemFilters, ViolationFilters
from panel.settings import Settings

ANALYSIS_STATUSES = ("pending", "processing", "done", "error", "skipped_by_policy")
RISK_LEVELS = ("high", "medium", "low", "none")
SEVERITIES = ("high", "medium", "low", "info")


def settings_of(request: Request) -> Settings:
    return request.app.state.settings


@contextmanager
def open_reader(request: Request) -> Iterator[Reader]:
    s = settings_of(request)
    with Reader.for_settings(s) as r:
        yield r


def _s(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value.strip()) if value and value.strip() else None
    except ValueError:
        return None


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "on", "true", "yes")


def _choice(value: str | None, allowed: tuple[str, ...]) -> str | None:
    value = _s(value)
    return value if value in allowed else None


def page_number(page: str | None = Query(None, description="1 dan boshlab")) -> int:
    try:
        return max(1, int(page or 1))
    except ValueError:
        return 1


def item_filters(
    channel: str | None = Query(None, description="kanal username"),
    date_from: str | None = Query(None, description="post sanasi, YYYY-MM-DD (Toshkent)"),
    date_to: str | None = Query(None, description="post sanasi, YYYY-MM-DD (Toshkent), shu kun ham kiradi"),
    status: str | None = Query(None, description="pending | processing | done | error"),
    risk: str | None = Query(None, description="high | medium | low | none"),
    category: str | None = Query(None, description="reklama toifasi, masalan FINANCE"),
    only_ads: str | None = Query(None, description="1: faqat reklama"),
    only_violations: str | None = Query(None, description="1: faqat buzilish signali bilan"),
    only_edited: str | None = Query(None, description="1: faqat tahrirlanganlar"),
    q: str | None = Query(None, description="matn bo'yicha qidiruv"),
    sort: str | None = Query(None, description="fetched (default) | posted"),
    all_scopes: str | None = Query(None, description="1: tahlil filtrlarida doiradan tashqari (out_of_scope) "
                                                      "tahlillar ham"),
    needs_review: str | None = Query(None, description="1: faqat inspektor tekshiruvi kerak bo'lganlar"),
    only_deleted: str | None = Query(None, description="1: faqat kanal o'chirgan postlar"),
) -> ItemFilters:
    return ItemFilters(
        channel=_s(channel), date_from=_date(date_from), date_to=_date(date_to),
        status=_choice(status, ANALYSIS_STATUSES), risk=_choice(risk, RISK_LEVELS), category=_s(category),
        only_ads=_flag(only_ads), only_violations=_flag(only_violations), only_edited=_flag(only_edited),
        q=_s(q), sort="posted" if sort == "posted" else "fetched", all_scopes=_flag(all_scopes),
        needs_review=_flag(needs_review), only_deleted=_flag(only_deleted),
    )


def violation_filters(
    category: str | None = Query(None),
    rule: str | None = Query(None),
    severity: str | None = Query(None, description="high | medium | low | info"),
    verified: str | None = Query(None, description="yes | no: iqtibos tasdiqlanganmi"),
    confirmed: str | None = Query(None, description="yes | no | unset: signal tasdiqlanganmi (unset = v3 dan oldingi)"),
    needs_review: str | None = Query(None, description="1: faqat tekshirish kerak bo'lgan signallar"),
    channel: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    all_scopes: str | None = Query(None, description="1: doiradan tashqari (out_of_scope) tahlillar ham"),
) -> ViolationFilters:
    return ViolationFilters(
        category=_s(category), rule=_s(rule), severity=_choice(severity, SEVERITIES),
        verified=_choice(verified, ("yes", "no")), confirmed=_choice(confirmed, ("yes", "no", "unset")),
        needs_review=_flag(needs_review), channel=_s(channel), date_from=_date(date_from),
        date_to=_date(date_to), all_scopes=_flag(all_scopes),
    )
