"""Uzbek labels for codes stored in the databases (statuses, risk levels, kinds)."""

from __future__ import annotations

LABELS: dict[str, dict[str, str]] = {
    "analysis_status": {"pending": "navbatda", "processing": "tahlil qilinmoqda", "done": "tahlil qilingan",
                        "error": "xato", "deferred": "kechiktirilgan",
                        "skipped_by_policy": "kanal darajasi bo'yicha o'tkazildi"},
    "tier": {"high": "high", "control": "control (nazorat)", "off": "off (yig'ilmaydi)"},
    "risk": {"high": "yuqori", "medium": "o'rta", "low": "past", "none": "yo'q"},
    "severity": {"high": "yuqori", "medium": "o'rta", "low": "past", "info": "ma'lumot"},
    "media_status": {"stored": "yuklangan", "queued": "navbatda", "deferred": "kechiktirilgan", "failed": "xato",
                     "too_large": "juda katta", "unavailable": "berilmaydi", "skipped": "o'tkazib yuborilgan",
                     "skipped_unsafe": "xavfli fayl (yuklanmadi)"},
    "source_status": {"ok": "ok", "pending": "hali yig'ilmagan", "preview_disabled": "veb-ko'rinish o'chiq",
                      "not_found": "topilmadi", "error": "xato"},
    "run_status": {"running": "ishlamoqda", "ok": "ok", "partial": "qisman", "error": "xato",
                   "skipped": "o'tkazildi", "aborted": "uzilgan"},
    "entity": {"url": "havola", "domain": "domen", "tg_link": "t.me havola", "tg_username": "@username",
               "phone": "telefon", "email": "email", "hashtag": "heshteg", "button_url": "tugma havolasi",
               "stir": "STIR", "license_no": "litsenziya raqami", "forward_source": "forward manbasi",
               "ref_link": "referal havola", "affiliate_id": "hamkor (affiliate) ID", "promo_code": "promokod",
               "file_name": "fayl nomi"},
    "chunk": {"post_text": "Post matni", "post_meta": "Post meta (tugma, havola, forward)",
              "image": "Rasm matni (OCR)", "video_audio": "Video nutqi", "video_frame": "Video kadri"},
    "stage": {"triage": "Triage (saralash)", "cheap": "Arzon klassifikatsiya", "scoring": "Xavf bahosi",
              "extract": "Ajratish", "features": "Belgilar (prefilter)", "classify": "Klassifikatsiya",
              "select_rules": "Qoidalar tanlovi", "registry": "Reyestr", "legal_check": "Huquqiy tekshiruv",
              "verify": "Iqtibos tekshiruvi", "summary": "Xulosa"},
    "api_stage": {"classify": "Klassifikatsiya", "vision": "OCR / kadr tavsifi (vision)", "stt": "Nutq (STT)",
                  "legal": "Huquqiy tekshiruv", "summary": "Xulosa"},
    "trigger": {"queue": "navbat", "manual": "qo'lda", "dry": "sinov (dry)", "eval": "baholash",
                "tahlilsiz": "tahlilga bog'lanmagan", "run-once": "run-once (bir martalik)", "daemon": "daemon",
                "stratified": "tabaqalangan namuna"},
    "scope": {"uz": "O'zbekiston", "out_of_scope": "doiradan tashqari", "unknown": "noma'lum"},
    "tier": {"skip": "o'tkazildi (skip)", "cheap": "arzon (cheap)", "full": "to'liq (full)"},
    "precedent_kind": {"company": "kompaniya", "page": "sahifa"},
    "match": {"exact": "aniq", "fuzzy": "taxminiy", "visual": "tasvir tavsifida", "none": "topilmadi"},
    "event": {"new_post": "yangi post", "edit": "tahrir", "analysis_done": "tahlil", "analysis_error": "xato",
              "parser_error": "parser"},
    # Core v3. Registry wording is the core's own (yadro/evidence.py REGISTRY_RESULTS,
    # yadro/registries/match.py): a registry miss is never a verdict, so "no_match" only says the list
    # has no such entry. tests/test_v3.py checks these copies against the core.
    "registry_result": {"match": "rasmiy ro'yxatda topildi", "no_match": "rasmiy ro'yxatda topilmadi",
                        "ambiguous": "bir nechta mos yozuv - aniqlashtirish kerak",
                        "not_applicable": "tekshirilmadi / reyestr mavjud emas",
                        "expired": "litsenziya muddati o'tgan"},
    "registry_reason": {"service_none": "litsenziya talab qiladigan xizmat aniqlanmadi",
                        "no_registry_for_service": "bu xizmat uchun reyestr ulanmagan",
                        "registry_unavailable": "reyestr yuklanmagan yoki bo'sh",
                        "strong_key_not_found": "postdagi STIR/litsenziya raqami ro'yxatdagi yozuvga mos emas",
                        "not_found": "ro'yxatda mos yozuv yo'q", "several_rows": "bir nechta yozuvga mos keldi"},
    "service": {"umra": "umra", "bank": "bank", "mfo": "mikromoliya", "lombard": "lombard",
                "payment": "to'lov xizmati", "developer": "quruvchi", "crypto": "kripto", "medical": "tibbiy xizmat",
                "education": "ta'lim xizmati", "none": "-"},
    "key_type": {"stir": "STIR", "license_no": "litsenziya raqami", "domain": "domen", "phone": "telefon",
                 "name": "nom"},
    "registry_status": {"expired": "muddati o'tgan", "terminated": "bekor qilingan",
                        "suspended": "to'xtatib turilgan", "unknown": "noma'lum", "active": "amal qiladi"},
    "advertiser_type": {"company": "kompaniya", "individual": "jismoniy shaxs", "unknown": "noma'lum"},
    "node_type": {"channel": "kanal", "group": "guruh", "user": "shaxs", "bot": "bot", "unknown": "noma'lum"},
    "probe_status": {"ok": "tekshirildi", "preview_disabled": "veb-ko'rinish o'chiq", "not_found": "topilmadi",
                     "error": "xato"},
    "edge_kind": {"forward": "forward", "mention": "eslatma (@)", "tg_link": "t.me havola", "button": "tugma",
                  "shared_affiliate": "umumiy hamkor ID", "shared_promo": "umumiy promokod",
                  "shared_phone": "umumiy telefon"},
}

DELETED_BADGE = "post kanal tomonidan o'chirilgan, nusxa saqlangan"
PRE_V3 = "belgilanmagan (v3 dan oldingi)"

LIGHT_TEXT = {"green": "yaxshi", "yellow": "e'tibor", "red": "muammo", "grey": "ishlamayapti"}


def label(value, kind: str) -> str:
    if value is None:
        return "—"
    return LABELS.get(kind, {}).get(str(value), str(value))
