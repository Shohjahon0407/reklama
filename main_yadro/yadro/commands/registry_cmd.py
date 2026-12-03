"""registry fetch | list | check: the official licence registries (yadro/registries/)."""

from __future__ import annotations

import hashlib
import sys

from yadro.config import load_settings
from yadro.registries import SERVICES, check_subject, load_registries, make_subject, review_reasons, umra_signal
from yadro.registries.sources import SOURCES, fetch_registries

# `list` and `check` only read; `fetch` refuses itself on a DATA_ROOT snapshot (see _fetch).
READ_ONLY_SAFE = {"registry"}


def register(sub) -> dict:
    p = sub.add_parser("registry", help="litsenziya reyestrlari: yuklab olish, ro'yxat, qo'lda tekshirish")
    rs = p.add_subparsers(dest="registry_command", required=True)
    f = rs.add_parser("fetch", help="rasmiy saytdan yuklab olish: knowledge/registries/<name>.csv + .meta.yaml")
    f.add_argument("name", nargs="?", choices=list(SOURCES), help="bitta reyestr")
    f.add_argument("--all", action="store_true", help="hammasi")
    f.add_argument("--force", action="store_true",
                   help="qatorlar soni keskin kamaygan bo'lsa ham yozish (odatda oldingi fayllar saqlanadi)")
    rs.add_parser("list", help="yuklangan reyestrlar: qatorlar, manba, sana, TODO")
    c = rs.add_parser("check", help="qo'lda tekshirish: natija pipeline'dagi bilan bir xil")
    c.add_argument("--service", required=True, choices=SERVICES)
    c.add_argument("--name", help="reklama beruvchi nomi")
    c.add_argument("--stir")
    c.add_argument("--license", help="litsenziya raqami")
    c.add_argument("--phone")
    c.add_argument("--domain")
    return {"registry": cmd_registry}


def cmd_registry(args) -> int:
    settings = load_settings()
    return {"fetch": _fetch, "list": _list, "check": _check}[args.registry_command](args, settings)


def _fetch(args, settings) -> int:
    if settings.read_only:
        print("registry fetch: DATA_ROOT faqat o'qish uchun nusxa; reyestr yuklab olinmaydi", file=sys.stderr)
        return 2
    if bool(args.name) == bool(args.all):
        print("registry fetch: reyestr nomini yoki --all ni bering", file=sys.stderr)
        return 2
    from yadro.app import setup_logging

    setup_logging(settings)
    reports = fetch_registries(settings, list(SOURCES) if args.all else [args.name], force=args.force)
    for r in reports:
        if r.status == "ok":
            print(f"ok    {r.name:26} {r.rows:4} qator  {r.source_url}  (fetched_at {r.fetched_at})")
        elif r.status == "todo":
            print(f"TODO  {r.name:26}    0 qator  {r.message}")
        else:
            print(f"XATO  {r.name:26} {r.message} (oldingi fayllar o'zgarmadi)")
        for note in r.notes if r.status == "ok" else []:
            print(f"      - {note}")
    return 1 if any(r.status == "failed" for r in reports) else 0


def _list(args, settings) -> int:
    regs = load_registries(settings.knowledge_dir)
    for name, reg in regs.items():
        state = "TODO" if reg.todo else ("eski format" if reg.legacy else "ok")
        print(f"{name:26} {len(reg.rows):4} qator  {state:11} xizmat: {', '.join(reg.services) or '-'}  "
              f"fetched_at {reg.fetched_at or '-'}  verified={str(bool(reg.meta.get('verified'))).lower()}")
        print(f"    manba: {reg.source_url or '-'}")
        if reg.todo:
            print(f"    TODO: {reg.todo}")
        recorded = reg.meta.get("sha256")
        if recorded and not reg.legacy and hashlib.sha256(reg.path.read_bytes()).hexdigest() != recorded:
            print("    ogohlantirish: CSV meta.yaml dagi sha256 ga mos emas (fayl qo'lda o'zgartirilganmi?)")
    for name in SOURCES:
        if name not in regs:
            print(f"{name:26}    - qator  yuklanmagan (python -m yadro registry fetch {name})")
    return 0


def _check(args, settings) -> int:
    regs = load_registries(settings.knowledge_dir)
    subject = make_subject(args.service, args.name, stirs=[args.stir] if args.stir else [],
                           license_nos=[args.license] if args.license else [],
                           phones=[args.phone] if args.phone else [], domains=[args.domain] if args.domain else [])
    checks = check_subject(regs, subject, settings.registries)
    for c in checks:
        key = f" kalit={c.key_type} {c.key_value!r} ishonch={c.confidence}" if c.key_type else ""
        print(f"{c.registry}: {c.result}{key} needs_review={str(c.needs_review).lower()}")
        if c.row is not None:
            r = c.row
            print(f"    yozuv: {r.name_raw} | STIR {r.stir or '-'} | litsenziya {r.license_no or '-'} | "
                  f"holati {r.status} | muddati {r.license_valid_until or '-'} | {r.region or '-'}")
        print(f"    {c.fact()}")
    reasons = review_reasons(checks)
    print(f"needs_review: {str(bool(reasons)).lower()}" + (f" ({'; '.join(reasons)})" if reasons else ""))
    if signal := umra_signal(checks):
        print(f"xavf darajasi: kamida high ({signal})")
    return 0
