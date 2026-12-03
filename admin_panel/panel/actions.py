"""The panel's only writes. Each goes through the module that owns the data:

- immediate scan: parser.scans and the collector CLI
- watch list:    telegram_channels_door parser.manage (same code as `python -m parser add-channel`)
- re-analysis:   main_yadro.readers door1.mark_status (same as `python -m yadro reprocess`)
- source check:  yadro.knowledge.mark_source_verified

Every attempt, successful or not, is appended to logs/actions.log as one JSON line.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from panel import timefmt
from panel.data.db import Reader
from panel.data.system import lock_holder
from panel.data.door1 import item_status
from panel.data.knowledge import load_view
from panel.schemas import ActionOut
from panel.settings import Settings

OPERATOR_MAX = 64
REQUEUE_FROM = ("done", "error")
PROBE_RETRIES = 1
PROBE_TIMEOUT_SEC = 15.0


class ActionError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class Actor:
    name: str
    auth_user: str | None = None
    ip: str | None = None


def clean_operator(raw: str | None) -> str:
    name = " ".join((raw or "").split())
    if len(name) < 2 or len(name) > OPERATOR_MAX or any(ord(ch) < 32 or ch in "<>" for ch in name):
        raise ActionError(f"Ismingizni kiriting (2–{OPERATOR_MAX} belgi): harakat jurnaliga yoziladi.", 422)
    return name


# --- journal --------------------------------------------------------------------------------

_journals: dict[Path, logging.Logger] = {}
_journal_lock = threading.Lock()


def _journal(logs_dir: Path) -> logging.Logger:
    with _journal_lock:
        logger = _journals.get(logs_dir)
        if logger is None:
            logs_dir.mkdir(parents=True, exist_ok=True)
            logger = logging.getLogger(f"panel.actions.{len(_journals)}")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            handler = logging.handlers.RotatingFileHandler(logs_dir / "actions.log", maxBytes=5 * 1024 * 1024,
                                                           backupCount=5, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(handler)
            _journals[logs_dir] = logger
        return logger


def record(settings: Settings, actor: Actor | None, action: str, params: dict, result: ActionOut) -> None:
    entry = {
        "at": timefmt.utcnow().isoformat(timespec="seconds"),
        "operator": actor.name if actor else None,
        "auth_user": actor.auth_user if actor else None,
        "ip": actor.ip if actor else None,
        "action": action,
        "params": params,
        "ok": result.ok,
        "message": result.message,
        "data": result.data,
    }
    _journal(settings.logs_dir).info(json.dumps(entry, ensure_ascii=False, default=str))


DEMO_REFUSAL = "DEMO nusxa (DATA_ROOT): panel faqat o'qiydi, harakatlar o'chirilgan."


def _demo(action: str) -> tuple[ActionOut, int]:
    # Nothing is written, not even the journal: a snapshot folder stays exactly as it was made.
    return ActionOut(ok=False, action=action, message=DEMO_REFUSAL), 403


def _run(settings: Settings, actor: Actor | None, action: str, params: dict, fn) -> tuple[ActionOut, int]:
    if settings.read_only:
        return _demo(action)
    try:
        if actor is None:
            raise ActionError("Ismingizni kiriting: harakat jurnaliga yoziladi.", 422)
        message, data = fn()
        result, status = ActionOut(ok=True, action=action, message=message, data=data), 200
    except ActionError as e:
        result, status = ActionOut(ok=False, action=action, message=e.message), e.status
    except Exception as e:  # never lose the journal line, whatever went wrong
        result, status = ActionOut(ok=False, action=action, message=f"Kutilmagan xato: {type(e).__name__}: {e}"), 500
    record(settings, actor, action, params, result)
    return result, status


async def _run_async(settings: Settings, actor: Actor | None, action: str, params: dict, fn) -> tuple[ActionOut, int]:
    if settings.read_only:
        return _demo(action)
    try:
        if actor is None:
            raise ActionError("Ismingizni kiriting: harakat jurnaliga yoziladi.", 422)
        message, data = await fn()
        result, status = ActionOut(ok=True, action=action, message=message, data=data), 200
    except ActionError as e:
        result, status = ActionOut(ok=False, action=action, message=e.message), e.status
    except Exception as e:
        result, status = ActionOut(ok=False, action=action, message=f"Kutilmagan xato: {type(e).__name__}: {e}"), 500
    record(settings, actor, action, params, result)
    return result, status


# --- parser ---------------------------------------------------------------------------------


def parser_settings(settings: Settings, probe: bool = False):
    from parser.settings import load_settings as load_parser_settings

    if settings.sandbox and settings.channels_yaml is None:
        # The default channels.yaml belongs to the real parser; the database here is a sandbox copy.
        raise ActionError("Sandbox rejimida kanal ro'yxati o'zgartirilmaydi: channels.yaml haqiqiy parserga tegishli, "
                          "baza esa sandbox nusxasi (kerak bo'lsa PANEL_CHANNELS_YAML bering).", 409)
    overrides = {"data_dir": settings.door1_data_dir}
    if settings.channels_yaml is not None:
        overrides["channels_path"] = settings.channels_yaml
    ps = load_parser_settings(**overrides)
    if probe:
        # A page request must not wait through the daemon's long backoff (5 tries, up to 2 minutes).
        ps.http.max_retries = min(ps.http.max_retries, PROBE_RETRIES)
        ps.http.timeout_sec = min(ps.http.timeout_sec, PROBE_TIMEOUT_SEC)
    return ps


@contextmanager
def parser_store(ps) -> Iterator:
    from db.session import make_engine, make_session_factory
    from parser.store import Store

    if ps.db_url.startswith("sqlite") and not (ps.data_dir / "door1.db").exists():
        raise ActionError(f"door1.db topilmadi ({ps.data_dir}): parser hali ishga tushmagan", 503)
    engine = make_engine(ps.db_url)
    try:
        yield Store(make_session_factory(engine), ps.data_dir)
    finally:
        engine.dispose()


_scan_launches: set[str] = set()
_scan_launch_lock = threading.Lock()


def _launch_scan(ps, scan_id: str) -> None:
    from parser.scans import ScanQueue

    env = {**os.environ, "DOOR1_DATA_DIR": str(ps.data_dir)}
    argv = [sys.executable, "-m", "parser", "scan-queued", scan_id, "--channels-file", str(ps.channels_path)]
    with _scan_launch_lock:
        if scan_id in _scan_launches:
            return
        process = subprocess.Popen(argv, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _scan_launches.add(scan_id)

    def reap():
        try:
            if process.wait() != 0:
                with parser_store(ps) as store:
                    ScanQueue(store.Session).fail_pending(scan_id)
        finally:
            with _scan_launch_lock:
                _scan_launches.discard(scan_id)

    threading.Thread(target=reap, daemon=True).start()


def request_scan(settings: Settings, actor: Actor | None) -> tuple[ActionOut, int]:
    from db.models import ScanCycle
    from parser.__main__ import AlreadyRunning, single_instance
    from parser.scans import ScanQueue
    from sqlalchemy import inspect

    def do():
        ps = parser_settings(settings)
        with parser_store(ps) as store:
            with store.Session() as session:
                if not inspect(session.connection()).has_table(ScanCycle.__tablename__):
                    raise ActionError("Skan uchun parser bazasini yangilash kerak.", 503)
            queue = ScanQueue(store.Session)
            holder = lock_holder(ps.data_dir / ".parser.lock")
            scan_id, created = queue.request()
            if not created and holder.checked and holder.pid is None and queue.pending() is None:
                try:
                    with single_instance(ps):
                        queue.interrupt_running()
                        scan_id, created = queue.request()
                except AlreadyRunning:
                    pass
            if created or (holder.pid is None and queue.pending() == scan_id):
                try:
                    _launch_scan(ps, scan_id)
                except OSError as error:
                    queue.fail_pending(scan_id)
                    raise ActionError("Parserni ishga tushirib bo'lmadi.", 503) from error
        return ("Skan so'rovi qabul qilindi." if created else "Skan allaqachon navbatda yoki davom etmoqda.",
                {"scan_id": scan_id, "created": created})

    result, status = _run(settings, actor, "request_scan", {}, do)
    return result, 202 if result.ok else status


_ADD_REASONS = {
    "invalid": ("Username noto'g'ri: 4–32 belgi, harf bilan boshlanadi (masalan @kunuz yoki t.me/kunuz).", 422),
    "invalid_category": ("Toifa faqat lotin harflari, raqam, _ va - dan iborat bo'lishi mumkin (32 belgigacha).", 422),
    "invalid_tier": ("Daraja (tier) tanlang: high, control yoki off.", 422),
    "private_link": ("Yopiq taklif havolasi (t.me/+…, joinchat) qabul qilinmaydi: faqat ochiq kanallar.", 422),
    "not_found": ("Bunday ochiq kanal topilmadi (yoki bu kanal emas: guruh yoki foydalanuvchi).", 404),
    "probe_failed": ("Telegram'ga ulanib bo'lmadi, kanal tekshirilmadi. Keyinroq qayta urinib ko'ring.", 503),
}


TIERS = ("high", "control", "off")
TIER_TEXT = {"high": "high (to'liq yig'iladi va tahlil qilinadi)", "control": "control (nazorat namunasi)",
             "off": "off (yig'ilmaydi)"}


def _tier(tier: str | None) -> str:
    # The parser's CLI always asks for a tier; without one a channel would be listed but never collected.
    value = (tier or "").strip().lower()
    if value not in TIERS:
        raise ActionError(_ADD_REASONS["invalid_tier"][0], 422)
    return value


async def add_channel(settings: Settings, actor: Actor | None, username: str, category: str | None,
                      fetcher=None, tier: str | None = None) -> tuple[ActionOut, int]:
    from parser.manage import add_channel as parser_add_channel

    async def do():
        level = _tier(tier)
        ps = parser_settings(settings, probe=True)
        with parser_store(ps) as store:
            res = await parser_add_channel(ps, store, username, category, added_by=f"panel:{actor.name}",
                                           probe=True, fetcher=fetcher, tier=level)
        data = {"username": res.username, "reason": res.reason, "probe_status": res.probe_status,
                "probe_detail": res.probe_detail, "source_id": res.source_id}
        if not res.ok:
            text, status = _ADD_REASONS.get(res.reason, (res.message, 400))
            raise ActionError(text + (f" ({res.probe_detail})" if res.probe_detail else ""), status)
        if res.reason == "added":
            msg = (f"@{res.username} kuzatuv ro'yxatiga qo'shildi (daraja {level}). "
                   + ("Parser uni keyingi aylanishda yig'adi." if level != "off" else "Daraja off: yig'ilmaydi."))
        elif res.reactivated:
            msg = f"@{res.username} ro'yxatda nofaol edi — qayta faollashtirildi."
        else:
            msg = f"@{res.username} allaqachon ro'yxatda (faol)."
        if res.probe_status == "preview_disabled":
            msg += " Diqqat: kanalning veb-ko'rinishi o'chirilgan, postlari yig'ilmaydi."
        elif res.probe_status == "error":
            msg += f" Diqqat: tekshiruvda xato ({res.probe_detail}); kanal baribir qo'shildi."
        return msg, data

    return await _run_async(settings, actor, "add_channel",
                            {"username": username, "category": category, "tier": tier}, do)


def set_tier(settings: Settings, actor: Actor | None, username: str, tier: str | None) -> tuple[ActionOut, int]:
    """parser.manage.set_tier: channels.yaml + sources; the parser also journals it in door1_data/logs."""
    from parser.channels import ChannelConfigError
    from parser.manage import set_tier as parser_set_tier

    def do():
        level = _tier(tier)
        ps = parser_settings(settings)
        try:
            with parser_store(ps) as store:
                res = parser_set_tier(ps, store, username, level, actor=f"panel:{actor.name}")
        except ChannelConfigError as e:
            status = 404 if "not" in str(e) and "list" in str(e) else 409
            raise ActionError(f"Daraja o'zgarmadi: {e}", status) from e
        if not res.changed:
            return f"@{res.username} darajasi allaqachon {res.tier}.", {"username": res.username, "tier": res.tier}
        return (f"@{res.username} darajasi {res.old_tier} → {res.tier}. Parser keyingi aylanishda hisobga oladi; "
                "postlar, snapshotlar va media o'chirilmaydi.",
                {"username": res.username, "old_tier": res.old_tier, "tier": res.tier})

    return _run(settings, actor, "set_tier", {"username": username, "tier": tier}, do)


def set_channel_active(settings: Settings, actor: Actor | None, username: str, active: bool) -> tuple[ActionOut, int]:
    from parser.channels import ChannelConfigError
    from parser.manage import set_channel_active as parser_set_active

    def do():
        ps = parser_settings(settings)
        try:
            with parser_store(ps) as store:
                res = parser_set_active(ps, store, username, active)
        except ChannelConfigError as e:
            status = 404 if "not in the watch list" in str(e) else 409
            raise ActionError(f"O'zgartirib bo'lmadi: {e}", status) from e
        state = "faollashtirildi (yig'ish davom etadi)" if active else "o'chirildi (yig'ish to'xtaydi, tarix saqlanadi)"
        msg = f"@{res.username} {state}." if res.changed else f"@{res.username} allaqachon shu holatda edi."
        if res.appended:
            msg += " Kanal channels.yaml'da yo'q edi — fayl oxiriga qo'shildi."
        return msg, {"username": res.username, "active": res.active, "changed": res.changed, "appended": res.appended}

    return _run(settings, actor, "set_channel_active", {"username": username, "active": active}, do)


# --- core -----------------------------------------------------------------------------------


def requeue_item(settings: Settings, actor: Actor | None, item_id: str) -> tuple[ActionOut, int]:
    from main_yadro.readers import door1 as door1_reader

    def do():
        with Reader.for_settings(settings) as r:
            status = item_status(r, item_id)
        if status is None:
            raise ActionError("Post topilmadi.", 404)
        if status not in REQUEUE_FROM:
            raise ActionError(f"Post hozir '{status}' holatida: faqat 'done' yoki 'error' holatidagi postni "
                              "qayta tahlilga yuborish mumkin.", 409)
        if not door1_reader.mark_status(item_id, "pending", expect=REQUEUE_FROM, data_dir=settings.door1_data_dir):
            raise ActionError("Holat shu orada o'zgardi (yadro yoki parser yozdi). Sahifani yangilab qayta urining.", 409)
        msg = ("Post qayta tahlil navbatiga qo'yildi (pending). Yadro ishlayotgan bo'lsa, uni keyingi partiyada "
               "oladi. Qoidalar va promptlar o'zgarmagan bo'lsa, natija keshdan bir xil chiqadi.")
        if status == "error":
            msg += " Xato holatidan qaytgan post uchun bitta urinish beriladi."
        return msg, {"item_id": item_id, "from": status, "to": "pending"}

    return _run(settings, actor, "requeue_item", {"item_id": item_id}, do)


def verify_source(settings: Settings, actor: Actor | None, ref: str) -> tuple[ActionOut, int]:
    import yaml
    from pydantic import ValidationError

    from yadro.knowledge import KnowledgeError, mark_source_verified

    def do():
        view = load_view(settings.knowledge_dir)
        source = view.sources.get(ref)
        if source is None:
            raise ActionError(f"Manba topilmadi: {ref}", 404)
        if source.verified:
            raise ActionError(f"{source.label} allaqachon tasdiqlangan ({source.verified_by or '—'}).", 409)
        if source.error:
            raise ActionError(f"{source.label}: fayl xato ({source.file}), avval uni tuzating.", 409)
        try:
            path = mark_source_verified(settings.knowledge_dir, ref, actor.name)
        except (KnowledgeError, ValidationError, yaml.YAMLError, ValueError) as e:
            # the file may also have been broken between the page load and this click
            raise ActionError(f"Tasdiqlab bo'lmadi: {e}", 409) from e
        return (f"{source.label} tasdiqlandi ({actor.name}). Ishlab turgan yadro buni qayta ishga tushgandan "
                "keyin hisobga oladi.", {"ref": ref, "file": str(path)})

    return _run(settings, actor, "verify_source", {"ref": ref}, do)
